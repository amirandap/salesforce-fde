"""Entry points for AWS Lambda. The image runs them with `python -m awslambdaric`."""

import json
import logging
import os
from functools import lru_cache
from typing import Any

import boto3
from mangum import Mangum

from . import telemetry
from .aws import operating_settings, with_secret
from .changes import Workflow
from .cli import connect
from .deliveries import Deliveries
from .http import JwtVerifier, RemoteSettings, build_app
from .jobs import Jobs
from .llm import Bedrock
from .operating import Operating
from .slack import Slack

# It logs the text of every tool error, and that text can name a customer.
logging.getLogger("mcp").setLevel(logging.WARNING)


@lru_cache(maxsize=1)
def _remote() -> tuple[RemoteSettings, JwtVerifier]:
    settings = RemoteSettings.from_env(os.environ)
    return settings, JwtVerifier(settings)


def mcp(event: dict, context: Any) -> dict:
    """One API Gateway request. The Salesforce session and the signing keys outlive it."""
    settings, verifier = _remote()
    arn = os.environ.get("CHANGES_WORKFLOW_ARN")
    # A request without a token gets no further than the sign in, so it costs no read.
    signed_in = "authorization" in event["headers"]
    chosen = operating_settings().current() if signed_in else Operating()
    workflow = model = None
    offers: frozenset[str] = frozenset()
    if arn and chosen.approvals_enabled:
        workflow = Workflow(arn, boto3.client("stepfunctions"), chosen.approval_hours)
        if offers := chosen.offers:
            model = Bedrock.from_env(os.environ)
    app = build_app(
        connect, settings, chosen.rules, verifier, workflow, model, chosen.renewal_rules, offers
    )
    # The app object serves a single start and stop, and Mangum does both on every request.
    return Mangum(app, lifespan="on")(event, context)


def jobs(event: dict, context: Any) -> None:
    """Messages from the jobs queue. An error sends the message back to be tried again."""
    queue = boto3.client("sqs")

    def enqueue(message: dict, group: str) -> None:
        queue.send_message(
            QueueUrl=os.environ["JOBS_QUEUE_URL"],
            MessageBody=json.dumps(message),
            MessageGroupId=group,
        )

    slack = Slack.from_env(with_secret(os.environ, source="SLACK_SECRET_ARN"))
    deliveries = Deliveries(boto3.resource("dynamodb").Table(os.environ["DELIVERIES_TABLE"]))
    chosen = operating_settings().current()
    workflow = model = None
    if chosen.emails_enabled:
        arn = os.environ["CHANGES_WORKFLOW_ARN"]
        workflow = Workflow(arn, boto3.client("stepfunctions"), chosen.approval_hours)
        model = Bedrock.from_env(os.environ)
    worker = Jobs(connect(), slack, chosen, enqueue, deliveries, workflow, model)
    for record in event["Records"]:
        message = json.loads(record["body"])
        with telemetry.operation(f"job.{message.get('job')}"):
            worker.run(message)
