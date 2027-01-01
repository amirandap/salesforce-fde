"""Temporal behind the contract of engine.py."""

import asyncio
import dataclasses
import hashlib
import json
import os
from collections.abc import Coroutine, Iterable
from datetime import timedelta
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from temporalio.api.common.v1 import Payload
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.converter import (
    DataConverter,
    DefaultFailureConverterWithEncodedAttributes,
    PayloadCodec,
)
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from ..changes import Proposal
from ..config import ConfigError
from ..engine import Workflow, checked_id
from .workflows import APPROVALS, JOBS, Approval, Job

_ENCODING = b"binary/aes-gcm"


class Encrypted(PayloadCodec):
    """Temporal keeps the input and output of every step. They hold CRM text, so it gets them
    encrypted, errors included."""

    def __init__(self, key: bytes):
        self._key = AESGCM(key)

    async def encode(self, payloads: Iterable[Payload]) -> list[Payload]:
        return [self._seal(payload) for payload in payloads]

    async def decode(self, payloads: Iterable[Payload]) -> list[Payload]:
        return [self._open(payload) for payload in payloads]

    def _seal(self, payload: Payload) -> Payload:
        nonce = os.urandom(12)
        data = nonce + self._key.encrypt(nonce, payload.SerializeToString(), None)
        return Payload(metadata={"encoding": _ENCODING}, data=data)

    def _open(self, payload: Payload) -> Payload:
        if payload.metadata.get("encoding") != _ENCODING:
            return payload
        try:
            data = self._key.decrypt(payload.data[:12], payload.data[12:], None)
        except InvalidTag:
            raise ConfigError("TEMPORAL_DATA_KEY is not the key these runs started with") from None
        return Payload.FromString(data)


def converter(key: str) -> DataConverter:
    try:
        codec = Encrypted(bytes.fromhex(key))
    except ValueError:
        raise ConfigError("TEMPORAL_DATA_KEY must be 64 hexadecimal digits") from None
    return dataclasses.replace(
        DataConverter.default,
        payload_codec=codec,
        failure_converter_class=DefaultFailureConverterWithEncodedAttributes,
    )


async def connect() -> Client:
    missing = [n for n in ("TEMPORAL_ADDRESS", "TEMPORAL_DATA_KEY") if not os.environ.get(n)]
    if missing:
        raise ConfigError(f"Missing environment variables: {', '.join(missing)}")
    api_key = os.environ.get("TEMPORAL_API_KEY")
    return await Client.connect(
        os.environ["TEMPORAL_ADDRESS"],
        namespace=os.environ.get("TEMPORAL_NAMESPACE", "default"),
        api_key=api_key,
        tls=bool(api_key),
        data_converter=converter(os.environ["TEMPORAL_DATA_KEY"]),
    )


def workflow_id(proposal_id: str) -> str:
    return f"approval-{proposal_id}"


class Temporal:
    """Called from ordinary code, in a thread without an event loop."""

    def workflow(self, approval_hours: float) -> Workflow:
        return Approvals(approval_hours)

    def answer(self, item: dict, status: str) -> bool:
        return _run(_answer(item["id"], status))

    def enqueue(self, message: dict, group: str) -> None:
        _run(_enqueue(message))


class Approvals:
    def __init__(self, approval_hours: float):
        self._wait = int(approval_hours * 3600)

    def start(self, proposal: Proposal) -> None:
        _run(_start(proposal, self._wait))

    def status(self, proposal_id: str) -> str:
        return _run(_status(checked_id(proposal_id)))


def _run(work: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(work)


async def _start(proposal: Proposal, wait_seconds: int) -> None:
    client = await connect()
    try:
        await client.start_workflow(
            Approval.run,
            args=[proposal, wait_seconds],
            id=workflow_id(proposal["id"]),
            task_queue=APPROVALS,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        )
    except WorkflowAlreadyStartedError:
        pass


async def _status(proposal_id: str) -> str:
    client = await connect()
    run = client.get_workflow_handle(workflow_id(proposal_id), result_type=str)
    try:
        found = await run.describe()
    except RPCError as error:
        if error.status != RPCStatusCode.NOT_FOUND:
            raise
        raise ValueError(f"No proposal with id {proposal_id}") from None
    if found.status == WorkflowExecutionStatus.RUNNING:
        return "in progress"
    return await run.result() if found.status == WorkflowExecutionStatus.COMPLETED else "failed"


async def _answer(proposal_id: str, status: str) -> bool:
    client = await connect()
    try:
        await client.get_workflow_handle(workflow_id(proposal_id)).signal(Approval.decide, status)
    except RPCError as error:
        if error.status != RPCStatusCode.NOT_FOUND:
            raise
        return False
    return True


async def _enqueue(message: dict) -> None:
    client = await connect()
    digest = hashlib.sha256(json.dumps(message, sort_keys=True).encode()).hexdigest()
    await client.start_workflow(
        Job.run,
        message,
        id=f"job-{message['job']}-{digest[:32]}",
        task_queue=JOBS,
        # Equal messages share a run while it lasts. Later ones run again, and the table of
        # deliveries decides what was already sent.
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        execution_timeout=timedelta(days=1),
    )
