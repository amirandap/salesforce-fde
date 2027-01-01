import json
import re
import socket
from pathlib import Path

import pytest

from salesforce_fde import prompts, telemetry


@pytest.fixture
def lines(monkeypatch, capsys):
    monkeypatch.setenv("METRICS_NAMESPACE", "test")
    monkeypatch.setenv("_X_AMZN_TRACE_ID", "Root=1-abc;Parent=2;Sampled=1")
    return lambda: [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_one_record_per_operation(lines):
    with telemetry.operation("tool.search_accounts") as record:
        with telemetry.timed("salesforce"):
            pass
        record["returned"] = 3
    [line] = lines()
    assert (line["operation"], line["outcome"], line["errors"]) == ("tool.search_accounts", "ok", 0)
    assert (line["salesforce_calls"], line["returned"], line["trace_id"]) == (1, 3, "1-abc")
    [metrics] = line["_aws"]["CloudWatchMetrics"]
    assert all(metric["Name"] in line for metric in metrics["Metrics"])


def test_an_error_is_counted_without_its_text(lines):
    with pytest.raises(ValueError), telemetry.operation("job.meeting_brief"):
        raise ValueError("Elena Voss has no email")
    [line] = lines()
    assert (line["outcome"], line["error"], line["errors"]) == ("error", "ValueError", 1)
    assert "Elena" not in json.dumps(line)


def test_silent_unless_asked(capsys):
    with telemetry.operation("x"):
        pass
    assert capsys.readouterr().out == ""


def test_a_model_call_is_measured_by_prompt_and_linked_to_its_tool(lines):
    with telemetry.operation("tool.propose_from_notes") as tool:
        with telemetry.operation("model.call_notes", prompt="call_notes.v1") as record:
            record["cost_usd"] = 0.02
    model, _ = lines()
    assert model["parent_run_id"] == tool["run_id"]
    [metrics] = model["_aws"]["CloudWatchMetrics"]
    assert metrics["Dimensions"] == [["operation"], ["operation", "prompt"]]
    measured = {metric["Name"] for metric in metrics["Metrics"]}
    assert "cost_usd" in measured and "input_tokens" not in measured


@pytest.fixture
def daemon(monkeypatch):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.settimeout(1)
        address = f"127.0.0.1:{listener.getsockname()[1]}"
        monkeypatch.setenv("AWS_XRAY_DAEMON_ADDRESS", address)
        monkeypatch.setenv("_X_AMZN_TRACE_ID", "Root=1-abc;Parent=53995c3f42cd8ad8;Sampled=1")
        yield listener


def test_each_step_hangs_from_the_one_that_started_it(daemon):
    with pytest.raises(ValueError), telemetry.operation("tool.ask"):
        with telemetry.operation("model.crm_question", prompt="crm_question.v1"):
            with telemetry.timed("salesforce"):
                pass
        raise ValueError("Elena Voss has no email")
    sent = [daemon.recv(65535).decode() for _ in range(3)]
    assert all(text.startswith('{"format": "json", "version": 1}\n') for text in sent)
    assert "Elena" not in "".join(sent)
    query, model, tool = (json.loads(text.partition("\n")[2]) for text in sent)
    assert [step["name"] for step in (query, model, tool)] == [
        "salesforce",
        "model.crm_question",
        "tool.ask",
    ]
    assert (query["parent_id"], model["parent_id"]) == (model["id"], tool["id"])
    assert (tool["parent_id"], tool["trace_id"]) == ("53995c3f42cd8ad8", "1-abc")
    assert (model["annotations"], tool["fault"]) == ({"prompt": "crm_question.v1"}, True)
    assert all(len(step["id"]) == 16 for step in (query, model, tool))


def test_a_request_that_is_not_sampled_sends_nothing(daemon, monkeypatch):
    monkeypatch.setenv("_X_AMZN_TRACE_ID", "Root=1-abc;Parent=53995c3f42cd8ad8;Sampled=0")
    with telemetry.operation("tool.ask"):
        pass
    daemon.settimeout(0.05)
    with pytest.raises(TimeoutError):
        daemon.recv(65535)


def test_every_prompt_has_its_alarms():
    infra = Path(__file__).parent.parent / "infra" / "main.tf"
    [listed] = re.findall(r"model_operations\s+= (\[.*\])", infra.read_text())
    assert json.loads(listed) == sorted({name.partition(".")[0] for name in prompts.names()})
