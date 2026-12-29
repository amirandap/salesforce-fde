"""Entry points for AWS Lambda. The image runs them with `python -m awslambdaric`."""

import json
import os
from functools import lru_cache
from typing import Any

import boto3
from mangum import Mangum

from .aws import with_secret
from .cli import connect
from .http import JwtVerifier, RemoteSettings, build_app
from .jobs import Jobs
from .pipeline import Rules
from .slack import Slack


@lru_cache(maxsize=1)
def _remote() -> tuple[RemoteSettings, JwtVerifier]:
    settings = RemoteSettings.from_env(os.environ)
    return settings, JwtVerifier(settings)


def mcp(event: dict, context: Any) -> dict:
    """One API Gateway request. The Salesforce session and the signing keys outlive it."""
    settings, verifier = _remote()
    app = build_app(connect, settings, Rules.from_env(os.environ), verifier)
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
    worker = Jobs(
        connect(), slack, os.environ["SLACK_CHANNEL"], enqueue, Rules.from_env(os.environ)
    )
    for record in event["Records"]:
        worker.run(json.loads(record["body"]))
