"""Entry points for AWS Lambda. The image runs them with `python -m awslambdaric`."""

import base64
import json
import logging
import os
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

import boto3
from botocore.config import Config
from mangum import Mangum

from . import phone, telemetry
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
    asks = ("emails", "questions", "cases", "prospects", "phone")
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
        calls=_calls(),
    )
    for record in event["Records"]:
        message = json.loads(record["body"])
        with telemetry.operation(f"job.{message.get('job')}"):
            worker.run(message)


def _calls() -> phone.Calls | None:
    name = os.environ.get("CALLS_TABLE")
    return phone.Calls(boto3.resource("dynamodb").Table(name)) if name else None


def answer_phone(event: dict, context: Any) -> dict | None:
    """Everything of a call: Amazon Connect starts it, Amazon Lex sends each turn, and
    EventBridge says when it is over."""
    calls = _calls()
    if event.get("source") == "aws.connect":
        call_id = event["detail"]["contactId"]
        if calls.get(call_id):  # the instance can have calls that never came here
            engine().enqueue({"job": "call_ended", "call_id": call_id}, call_id)
        return None
    chosen, now = operating_settings().current(), datetime.now(UTC)
    if "Details" in event:
        contact = event["Details"]["ContactData"]
        if not chosen.phone_enabled:
            return phone.connect_answer("no", "", record=False)
        number = (contact.get("CustomerEndpoint") or {}).get("Address") or ""
        if not calls.get(contact["ContactId"]):  # Connect asks again when it got no answer
            started = now.isoformat(timespec="seconds")
            calls.save(phone.Call(id=contact["ContactId"], number=number, started=started))
        first = phone.notice(chosen.phone_notice, chosen.phone_notices, chosen.phone_record, number)
        text = f"Thank you for calling {chosen.phone_company}. {first}"
        return phone.connect_answer("yes", text, chosen.phone_record)
    attributes = event["sessionState"].get("sessionAttributes") or {}
    call = calls.get(attributes.get("contact_id") or "none")
    if not call or call.ended or not chosen.phone_enabled:
        return phone.lex_answer(event, "I will put you through to a person.", "person")
    line = phone.Line(
        connect(seconds=6),
        Bedrock.from_env(os.environ, seconds=8),
        calls,
        chosen.phone_rules,
        _write_for_call,
        now,
    )
    text = line.turn(call, event.get("inputTranscript") or "")
    return phone.lex_answer(event, text, call.ended, call.summary() if call.ended else "")


def _write_for_call(call_id: str) -> str:
    """The credential that writes is in another function. It takes only the id of the call."""
    limits = Config(connect_timeout=3, read_timeout=20, retries={"total_max_attempts": 1})
    answer = boto3.client("lambda", config=limits).invoke(
        FunctionName=os.environ["PHONE_WRITER"], Payload=json.dumps({"id": call_id})
    )
    if "FunctionError" in answer:
        return "unknown"
    return json.loads(answer["Payload"].read())["result"]


def _proposal(proposal_id: str) -> dict:
    """A proposal and how it ended. They are kept for longer than the reports look back."""
    table = boto3.resource("dynamodb").Table(os.environ["PROPOSALS_TABLE"])
    item = Proposals(table).get(proposal_id)
    return {**item, "proposal": json.loads(item["proposal"])} if item else {}
