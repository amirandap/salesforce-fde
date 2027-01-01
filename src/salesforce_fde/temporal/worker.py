"""The processes that do the work when the engine is Temporal.

worker   takes work from one queue, with the credentials of that queue and no others
setup    creates the tables and the schedules
"""

import asyncio
import json
import logging
import os
import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import boto3
from botocore.exceptions import ClientError
from temporalio import activity
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleUpdate,
)
from temporalio.worker import Worker

from .. import change_functions, functions
from ..approvals import Proposals
from .client import connect
from .workflows import APPROVALS, JOBS, WRITER, Approval, Job

log = logging.getLogger(__name__)
_TABLES = {
    "SETTINGS_TABLE": {"scope": "S", "version": "N"},
    "PROPOSALS_TABLE": {"id": "S"},
    "DELIVERIES_TABLE": {"id": "S"},
    "PROSPECTS_TABLE": {"id": "S"},
}
_SCHEDULES = {
    "pipeline-summary": ("0 * * * *", {"job": "pipeline_summary"}),
    "renewal-radar": ("0 * * * *", {"job": "renewal_radar"}),
    "find-prospects": ("0 * * * *", {"job": "find_prospects"}),
    "support-results": ("0 * * * *", {"job": "support_results"}),
    "billing-check": ("0 * * * *", {"job": "billing_check"}),
    "order-watch": ("0 * * * *", {"job": "order_watch"}),
    "commissions": ("0 * * * *", {"job": "commissions"}),
    "health": ("30 * * * *", {"job": "health"}),
    "find-meetings": ("*/15 * * * *", {"job": "find_meetings", "every_minutes": 15}),
    "find-cases": ("*/5 * * * *", {"job": "find_cases", "every_minutes": 5}),
}


@activity.defn
def ask(proposal: dict) -> None:
    # A try that posted the message and could not say so leaves nothing to ask.
    if _proposals().get(proposal["id"]).get("status", "pending") == "pending":
        change_functions.approvals({"proposal": proposal, "task_token": "temporal"}, None)


@activity.defn
def report(proposal: dict) -> None:
    change_functions.approvals({"proposal": proposal}, None)


@activity.defn
def end(proposal_id: str, status: str) -> str:
    return _proposals().end(proposal_id, status)


@activity.defn
def write(proposal_id: str) -> str:
    return change_functions.writer({"id": proposal_id}, None)["status"]


@activity.defn
def job(message: dict) -> None:
    functions.jobs({"Records": [{"body": json.dumps(message)}]}, None)


def _proposals() -> Proposals:
    return Proposals(boto3.resource("dynamodb").Table(os.environ["PROPOSALS_TABLE"]))


def worker(client: Client, queue: str) -> Worker:
    """It finishes what it has when it is told to stop. What is waiting stays in Temporal."""
    work = {
        APPROVALS: {"workflows": [Approval], "activities": [ask, report, end]},
        JOBS: {"workflows": [Job], "activities": [job]},
        WRITER: {"activities": [write]},
    }
    return Worker(
        client,
        task_queue=queue,
        activity_executor=ThreadPoolExecutor(5),
        max_concurrent_activities=5,
        graceful_shutdown_timeout=timedelta(seconds=25),
        **work[queue],
    )


async def serve(queue: str) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    for name in ("botocore", "httpx", "mcp"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # It logs the text of every error of an activity, and that text can name a customer.
    logging.getLogger("temporalio.activity").setLevel(logging.CRITICAL)
    stop = asyncio.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    async with worker(await connect(), queue):
        log.info("Taking work from %s", queue)
        await stop.wait()


async def setup() -> None:
    _create_tables()
    client = await connect()
    for name, (cron, message) in _SCHEDULES.items():
        await _schedule(client, name, cron, message)


async def _schedule(client: Client, name: str, cron: str, message: dict) -> None:
    schedule = Schedule(
        action=ScheduleActionStartWorkflow(
            Job.run,
            message,
            id=f"job-{name}",
            task_queue=JOBS,
            execution_timeout=timedelta(hours=1),
        ),
        spec=ScheduleSpec(cron_expressions=[cron]),
        # Each run looks at its own minutes, so none can be skipped because another is late.
        policy=SchedulePolicy(
            overlap=ScheduleOverlapPolicy.ALLOW_ALL, catchup_window=timedelta(hours=1)
        ),
    )
    try:
        await client.create_schedule(name, schedule)
    except ScheduleAlreadyRunningError:
        handle = client.get_schedule_handle(name)

        def replace(found) -> ScheduleUpdate:
            schedule.state = found.description.schedule.state  # one that was paused stays paused
            return ScheduleUpdate(schedule)

        await handle.update(replace)


def _create_tables() -> None:
    database = boto3.client("dynamodb")
    for variable, keys in _TABLES.items():
        kinds = zip(keys, ("HASH", "RANGE"), strict=False)
        try:
            database.create_table(
                TableName=os.environ[variable],
                KeySchema=[{"AttributeName": key, "KeyType": kind} for key, kind in kinds],
                AttributeDefinitions=[
                    {"AttributeName": key, "AttributeType": kind} for key, kind in keys.items()
                ],
                BillingMode="PAY_PER_REQUEST",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceInUseException":
                raise
