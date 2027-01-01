"""One record per operation, as a line of JSON that CloudWatch also reads as metrics.

Records say what ran, how long it took and how it ended. They never carry CRM text or names.
Nothing is written unless METRICS_NAMESPACE is set.

Inside Lambda each operation is also a step of the X-Ray trace, so one trace shows what the model
and Salesforce took of a request.
"""

import contextlib
import json
import os
import socket
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

# Measured only by some operations: calls to a model, and decisions on proposals.
_SOMETIMES = {
    "input_tokens": "Count",
    "output_tokens": "Count",
    "cost_usd": "None",
    "approved": "Count",
    "rejected": "Count",
}
_current: ContextVar[dict | None] = ContextVar("operation", default=None)


@contextmanager
def operation(name: str, **fields: Any) -> Iterator[dict]:
    """Measure one operation. Add to the yielded record what is only known at the end."""
    record = {"operation": name, "run_id": uuid.uuid4().hex, "outcome": "ok", **fields}
    record |= {"salesforce_calls": 0, "salesforce_ms": 0.0}
    if outer := _current.get():
        record["parent_run_id"] = outer["run_id"]
    token = _current.set(record)
    started = time.perf_counter()
    try:
        yield record
    except Exception as error:
        record |= {"outcome": "error", "error": type(error).__name__}
        raise
    finally:
        _current.reset(token)
        record["duration_ms"] = _since(started)
        _write(record)
        _trace(record, outer)


@contextmanager
def timed(service: str) -> Iterator[None]:
    """Count a call to another service in the operation that is running, if any."""
    started = time.perf_counter()
    try:
        yield
    finally:
        if record := _current.get():
            _trace({"operation": service, "duration_ms": _since(started)}, record, remote=True)
            record[f"{service}_calls"] = record.get(f"{service}_calls", 0) + 1
            record[f"{service}_ms"] = round(record.get(f"{service}_ms", 0) + _since(started), 1)


def report(name: str, group: str, **numbers: float) -> None:
    """Numbers that a report already told people, to draw them over time."""
    if not (namespace := os.environ.get("METRICS_NAMESPACE")):
        return
    metrics = {
        "Namespace": namespace,
        "Dimensions": [["report", "group"]],
        "Metrics": [{"Name": name, "Unit": "None"} for name in numbers],
    }
    about = {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [metrics]}
    print(json.dumps({"_aws": about, "report": name, "group": group, **numbers}), flush=True)


def _since(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def _write(record: dict) -> None:
    namespace = os.environ.get("METRICS_NAMESPACE")
    if not namespace:
        return
    metrics = {
        "Namespace": namespace,
        # With a prompt, also by version, to compare one with the next.
        "Dimensions": [["operation"], *([["operation", "prompt"]] if "prompt" in record else [])],
        "Metrics": [
            {"Name": "duration_ms", "Unit": "Milliseconds"},
            {"Name": "salesforce_ms", "Unit": "Milliseconds"},
            {"Name": "errors", "Unit": "Count"},
            *({"Name": name, "Unit": unit} for name, unit in _SOMETIMES.items() if name in record),
        ],
    }
    line = {
        "_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [metrics]},
        **record,
        "errors": int(record["outcome"] == "error"),
        "trace_id": os.environ.get("_X_AMZN_TRACE_ID", "").partition(";")[0].removeprefix("Root="),
    }
    print(json.dumps(line), flush=True)


def _trace(record: dict, parent: dict | None, remote: bool = False) -> None:
    """Send a finished step to the X-Ray daemon that Lambda runs next to the function.

    One datagram that nobody confirms, so it cannot slow or break the operation it describes.
    """
    daemon = os.environ.get("AWS_XRAY_DAEMON_ADDRESS")
    header = dict(
        part.partition("=")[::2] for part in os.environ.get("_X_AMZN_TRACE_ID", "").split(";")
    )
    if not daemon or header.get("Sampled") != "1" or "Parent" not in header:
        return
    end = time.time()
    step = {
        "type": "subsegment",
        "name": record["operation"],
        "id": record.get("run_id", uuid.uuid4().hex)[:16],
        "trace_id": header["Root"],
        "parent_id": parent["run_id"][:16] if parent else header["Parent"],
        "start_time": end - record["duration_ms"] / 1000,
        "end_time": end,
        "fault": record.get("outcome") == "error",
        "annotations": {key: record[key] for key in ("prompt", "error") if key in record},
    }
    if remote:
        step["namespace"] = "remote"
    host, _, port = daemon.rpartition(":")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out, contextlib.suppress(OSError):
        message = '{"format": "json", "version": 1}\n' + json.dumps(step)
        out.sendto(message.encode(), (host, int(port)))
