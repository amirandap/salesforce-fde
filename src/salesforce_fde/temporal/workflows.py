"""The same flow as infra/modules/approval_flow, and one that runs a job.

Temporal replays this code to rebuild a run that is waiting. A change in the order of the steps
breaks the ones that are open, unless it goes behind `workflow.patched`. tests/histories keeps
real runs, and a test replays them against this file.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy, SearchAttributeKey
from temporalio.exceptions import ActivityError, ApplicationError

# One queue for each set of credentials. Only the worker of "writer" can change Salesforce.
APPROVALS, JOBS, WRITER = "approvals", "jobs", "writer"

_ASK = RetryPolicy(initial_interval=timedelta(seconds=5), maximum_attempts=5)
_TABLE = RetryPolicy(initial_interval=timedelta(seconds=1), maximum_attempts=5)
_WRITE = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    maximum_interval=timedelta(seconds=300),
    maximum_attempts=6,
    non_retryable_error_types=["PermissionError"],
)
_JOB = RetryPolicy(initial_interval=timedelta(seconds=30), maximum_attempts=3)
_SCHEDULED = SearchAttributeKey.for_datetime("TemporalScheduledStartTime")


@workflow.defn
class Approval:
    """Holds a change to Salesforce until a person approves it."""

    def __init__(self) -> None:
        self._decision: str | None = None

    @workflow.signal
    def decide(self, status: str) -> None:
        self._decision = self._decision or status

    @workflow.run
    async def run(self, proposal: dict, wait_seconds: int) -> str:
        try:
            await workflow.execute_activity(
                "ask", proposal, start_to_close_timeout=timedelta(seconds=60), retry_policy=_ASK
            )
            status = await self._wait(proposal["id"], wait_seconds)
            if status == "approved":
                # Gets only the id. The writer reads the approval and the change from the table.
                status = await workflow.execute_activity(
                    "write",
                    proposal["id"],
                    task_queue=WRITER,
                    start_to_close_timeout=timedelta(seconds=120),
                    retry_policy=_WRITE,
                    result_type=str,
                )
        except ActivityError:
            status = await self._end(proposal["id"], "failed")
        try:
            await workflow.execute_activity(
                "report", proposal, start_to_close_timeout=timedelta(seconds=60), retry_policy=_ASK
            )
        except ActivityError:
            # The change already ended. A message that cannot be updated does not alter that.
            workflow.logger.warning("The message in Slack could not be updated")
        if status == "failed":
            # A change that was not written must not look like a success.
            raise ApplicationError("The proposal has the reason", type="NotApplied")
        return status

    async def _wait(self, proposal_id: str, seconds: int) -> str:
        try:
            await workflow.wait_condition(lambda: self._decision is not None, timeout=seconds)
        except TimeoutError:
            # Someone can have decided just now. The table knows, and the first one wins.
            return await self._end(proposal_id, "expired")
        return self._decision or ""

    async def _end(self, proposal_id: str, status: str) -> str:
        return await workflow.execute_activity(
            "end",
            args=[proposal_id, status],
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=_TABLE,
            result_type=str,
        )


@workflow.defn
class Job:
    """One message. A schedule also says the time it was due, not the time it ran."""

    @workflow.run
    async def run(self, message: dict) -> None:
        if due := workflow.info().typed_search_attributes.get(_SCHEDULED):
            message = {**message, "scheduled_at": due.isoformat()}
        await workflow.execute_activity(
            "job", message, start_to_close_timeout=timedelta(seconds=150), retry_policy=_JOB
        )
