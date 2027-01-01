"""Entry points for AWS Lambda. The image runs them with `python -m awslambdaric`."""

import base64
import json
import logging
import os
from functools import lru_cache
from typing import Any

import boto3
from mangum import Mangum

from . import telemetry
from .approvals import Proposals
from .aws import model_cost, operating_settings, with_secret
from .billing import Stripe
from .cli import connect
from .deliveries import Deliveries
from .engine import engine
from .http import JwtVerifier, RemoteSettings, build_app
from .jobs import Jobs
from .llm import Bedrock
from .operating import Operating
from .prospects import Research
from .slack import Slack, is_from_slack, read_question

# It logs the text of every tool error, and that text can name a customer.
logging.getLogger("mcp").setLevel(logging.WARNING)


@lru_cache(maxsize=1)
def _remote() -> tuple[RemoteSettings, JwtVerifier]:
    settings = RemoteSettings.from_env(os.environ)
    return settings, JwtVerifier(settings)


def mcp(event: dict, context: Any) -> dict:
    """One API Gateway request. The Salesforce session and the signing keys outlive it."""
    settings, verifier = _remote()
    # A request without a token gets no further than the sign in, so it costs no read.
    signed_in = "authorization" in event["headers"]
    chosen = operating_settings().current() if signed_in else Operating()
    workflow = model = None
    offers: frozenset[str] = frozenset()
    if "CHANGES_WORKFLOW_ARN" in os.environ and chosen.approvals_enabled:
        workflow = engine().workflow(chosen.approval_hours)
        if offers := chosen.offers:
            model = Bedrock.from_env(os.environ)
    app = build_app(
        connect, settings, chosen.rules, verifier, workflow, model, chosen.renewal_rules, offers
    )
    # The app object serves a single start and stop, and Mangum does both on every request.
    return Mangum(app, lifespan="on")(event, context)


def questions(event: dict, context: Any) -> dict:
    """Something happened in Slack. It answers at once, because Slack waits for three seconds."""
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()
    secret = with_secret(os.environ, source="SLACK_SIGNING_SECRET_ARN")["SLACK_SIGNING_SECRET"]
    if not is_from_slack(secret, event["headers"], body):
        return {"statusCode": 401}
    sent = json.loads(body)
    if sent.get("type") == "url_verification":
        return {"statusCode": 200, "body": sent["challenge"]}
    if message := read_question(sent):
        engine().enqueue(message, message["user"])
    return {"statusCode": 200}


def jobs(event: dict, context: Any) -> None:
    """Messages from the jobs queue. An error sends the message back to be tried again."""
    runs = engine()
    slack = Slack.from_env(with_secret(os.environ, source="SLACK_SECRET_ARN"))
    deliveries = Deliveries(boto3.resource("dynamodb").Table(os.environ["DELIVERIES_TABLE"]))
    chosen = operating_settings().current()
    workflow = model = None
    if chosen.approvals_enabled:
        workflow = runs.workflow(chosen.approval_hours)
    asks = ("emails", "questions", "cases", "prospects")
    if any(getattr(chosen, f"{name}_enabled") for name in asks):
        model = Bedrock.from_env(os.environ)
    stripe = None
    if chosen.billing_enabled and {"STRIPE_SECRET_ARN", "STRIPE_KEY"} & os.environ.keys():
        stripe = Stripe.from_env(with_secret(os.environ, source="STRIPE_SECRET_ARN"))
    url = os.environ.get("SF_DOMAIN", "")
    worker = Jobs(
        connect(),
        slack,
        chosen,
        runs.enqueue,
        deliveries,
        workflow,
        model,
        url,
        stripe,
        _proposal,
        model_cost,
        Research(boto3.resource("dynamodb").Table(os.environ["PROSPECTS_TABLE"])),
    )
    for record in event["Records"]:
        message = json.loads(record["body"])
        with telemetry.operation(f"job.{message.get('job')}"):
            worker.run(message)


def _proposal(proposal_id: str) -> dict:
    """A proposal and how it ended. They are kept for longer than the reports look back."""
    table = boto3.resource("dynamodb").Table(os.environ["PROPOSALS_TABLE"])
    item = Proposals(table).get(proposal_id)
    return {**item, "proposal": json.loads(item["proposal"])} if item else {}
