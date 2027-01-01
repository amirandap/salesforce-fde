"""What keeps the approvals waiting and the jobs running.

Step Functions and SQS by default. `WORKFLOW_ENGINE=temporal` uses Temporal instead, for teams that
already run it or are not on AWS. It is chosen when deploying: runs that are waiting stay where
they started. Both follow this contract, and tests/test_engines.py runs the same cases on both.
"""

import json
import os
import re
from typing import Any, Protocol

import boto3
from botocore.exceptions import ClientError

from .changes import Proposal
from .config import ConfigError

_OVER = ("TaskTimedOut", "TaskDoesNotExist", "InvalidToken")


class Workflow(Protocol):
    """Holds a proposal until a person decides, somebody answers or the time is over."""

    def start(self, proposal: Proposal) -> None:
        """Once for each id. Starting it again changes nothing, whatever happened to it."""

    def status(self, proposal_id: str) -> str:
        """ "in progress" until it ends, and then how it ended. ValueError when there is none."""


class Engine(Protocol):
    def workflow(self, approval_hours: int) -> Workflow: ...

    def answer(self, item: dict, status: str) -> bool:
        """Wake the workflow of a proposal. False when it is no longer waiting."""

    def enqueue(self, message: dict, group: str) -> None:
        """Run a job soon, with retries. The same message twice in a row may run once."""


def engine() -> Engine:
    name = os.environ.get("WORKFLOW_ENGINE", "aws")
    if name == "aws":
        return Aws()
    if name == "temporal":
        from .temporal.client import Temporal  # an optional dependency

        return Temporal()
    raise ConfigError("WORKFLOW_ENGINE must be aws or temporal")


def checked_id(proposal_id: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", proposal_id):
        raise ValueError("Not a proposal id")
    return proposal_id


class Aws:
    def workflow(self, approval_hours: int) -> Workflow:
        steps = boto3.client("stepfunctions")
        return StepFunctions(os.environ["CHANGES_WORKFLOW_ARN"], steps, approval_hours)

    def answer(self, item: dict, status: str) -> bool:
        output = json.dumps({"status": status})
        steps = boto3.client("stepfunctions")
        try:
            steps.send_task_success(taskToken=item["task_token"], output=output)
        except ClientError as error:
            if error.response["Error"]["Code"] not in _OVER:
                raise
            return False
        return True

    def enqueue(self, message: dict, group: str) -> None:
        boto3.client("sqs").send_message(
            QueueUrl=os.environ["JOBS_QUEUE_URL"],
            MessageBody=json.dumps(message),
            MessageGroupId=group,
        )


class StepFunctions:
    """The state machine in infra/modules/approval_flow."""

    def __init__(self, arn: str, steps: Any, approval_hours: float = 24):
        self._arn = arn
        self._steps = steps
        self._wait = int(approval_hours * 3600)

    def start(self, proposal: Proposal) -> None:
        try:
            self._steps.start_execution(
                stateMachineArn=self._arn,
                name=proposal["id"],
                input=json.dumps({"proposal": proposal, "wait_seconds": self._wait}),
            )
        except self._steps.exceptions.ExecutionAlreadyExists:
            pass

    def status(self, proposal_id: str) -> str:
        name = checked_id(proposal_id)
        arn = f"{self._arn.replace(':stateMachine:', ':execution:')}:{name}"
        try:
            run = self._steps.describe_execution(executionArn=arn)
        except self._steps.exceptions.ExecutionDoesNotExist:
            raise ValueError(f"No proposal with id {proposal_id}") from None
        if run["status"] == "RUNNING":
            return "in progress"
        return json.loads(run["output"])["status"] if run["status"] == "SUCCEEDED" else "failed"
