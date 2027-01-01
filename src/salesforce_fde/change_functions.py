"""Lambda entry points of the approval workflow. Each one runs with its own role.

approvals  asks in Slack and reports the outcome
decision   receives the click, the only one Slack can reach
writer     writes to Salesforce what someone approved
phone_writer  the other one, only for what a caller said yes to
archive    copies every step of a proposal to the audit bucket
"""

import base64
import json
import logging
import os
from typing import Any

import boto3
import httpx
from boto3.dynamodb.types import TypeDeserializer

from . import case_triage, changes, customer_email, deal_desk, phone, prospects, telemetry
from .approvals import AlreadyDecided, Proposals, ask, read_click, report
from .aws import email_of, operating_settings, with_secret
from .client import SalesforceClient
from .config import Settings
from .engine import engine
from .slack import Slack, is_from_slack

log = logging.getLogger(__name__)
_AUDITED = ("id", "status", "requester", "decided_by", "detail", "updated_at")


def approvals(event: dict, context: Any) -> None:
    slack = Slack.from_env(with_secret(os.environ, source="SLACK_SECRET_ARN"))
    asking = "task_token" in event
    proposal_id = event["proposal"]["id"]
    with telemetry.operation(
        "approval_request" if asking else "approval_report", proposal_id=proposal_id
    ):
        if asking:
            requester = email_of(event["proposal"]["requested_by"])
            channel = operating_settings().current().approvals_channel
            ask(_store(), slack, channel, event, requester)
        else:
            report(_store(), slack, proposal_id)


def decision(event: dict, context: Any) -> dict:
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()
    secret = with_secret(os.environ, source="SLACK_SIGNING_SECRET_ARN")["SLACK_SIGNING_SECRET"]
    if not is_from_slack(secret, event["headers"], body):
        return {"statusCode": 401}
    click = read_click(body)
    if not click:
        return {"statusCode": 200}
    with telemetry.operation("approval_decision", proposal_id=click["proposal_id"]) as record:
        problem = _decide(click, record)
        record["decision"] = "refused" if problem else click["status"]
        if problem:
            _reply(click["reply_to"], problem)
    return {"statusCode": 200}


def _decide(click: dict, record: dict) -> str | None:
    """Returns what to tell the person when the click changes nothing."""
    chosen, store = operating_settings().current(), _store()
    if click["user"] not in {*chosen.approvers, *chosen.senior_approvers}:
        return "You are not on the list of people who can approve changes."
    asked = json.loads(store.get(click["proposal_id"]).get("proposal", "{}"))
    if click["user"] not in chosen.can_approve(asked):
        return "This one needs someone from the list for big deals and discounts."
    try:
        item = store.decide(click["proposal_id"], click["status"], click["user"])
        # Counted once, by who worked out the change. Rejections show which prompt to improve.
        record[click["status"]] = 1
        record["prompt"] = json.loads(item["proposal"]).get("source", "assistant")
    except AlreadyDecided as error:
        item = error.item
        # Saved, but the workflow may not have heard about it. Pressing again tells it.
        if item.get("status") != click["status"]:
            return f"{error}."
    if not engine().answer(item, item["status"]):
        return "This proposal is no longer waiting for a decision."
    return None


def _reply(url: str, text: str) -> None:
    if not url.startswith("https://hooks.slack.com/"):
        return
    message = {"response_type": "ephemeral", "replace_original": False, "text": text}
    try:
        httpx.post(url, json=message, timeout=2)
    except httpx.HTTPError as error:
        log.warning("Could not reply in Slack: %s", type(error).__name__)


def writer(event: dict, context: Any) -> dict:
    """Takes only an id. What to write, and that it was approved, comes from the table."""
    store = _store()
    with telemetry.operation("change_apply", proposal_id=event["id"]) as record:
        item = store.get(event["id"])
        if item.get("status") in ("applied", "failed"):  # a previous try got this far
            return {"status": item["status"]}
        if item.get("status") != "approved":
            raise PermissionError("This proposal is not approved")
        client = SalesforceClient.from_settings(lambda: Settings.from_env(with_secret(os.environ)))
        proposal = json.loads(item["proposal"])
        write = changes.apply
        if "note" in proposal:
            write = deal_desk.save
        elif "case" in proposal:
            write = case_triage.save
        elif "record" in proposal:
            write = customer_email.save
        elif "prospect" in proposal:
            write = prospects.save
        status, detail = write(client, proposal)
        store.finish(event["id"], status, detail)
        record["result"] = status
        return {"status": status}


def phone_writer(event: dict, context: Any) -> dict:
    """Takes only the id of a call. What to write comes from the table, where the caller said
    yes, and it can only be a case or a meeting of the contact who proved who they are."""
    calls = phone.Calls(boto3.resource("dynamodb").Table(os.environ["CALLS_TABLE"]))
    with telemetry.operation("phone_write") as record:
        call = calls.get(event["id"])
        if not call:
            raise PermissionError("There is no such call")
        client = SalesforceClient.from_settings(
            lambda: Settings.from_env(with_secret(os.environ)), seconds=6
        )
        result = phone.write(client, call, operating_settings().current().phone_rules)
        record["result"] = result.split()[0]
        return {"result": result}


def archive(event: dict, context: Any) -> None:
    """Changes of the table, in order. Only a new status is worth keeping."""
    bucket = boto3.client("s3")
    read = TypeDeserializer().deserialize
    with telemetry.operation("audit_archive", records=len(event["Records"])):
        for record in event["Records"]:
            change = record["dynamodb"]
            after = {name: read(value) for name, value in change.get("NewImage", {}).items()}
            before = change.get("OldImage", {}).get("status", {}).get("S")
            if not after or after["status"] == before:
                continue
            entry = {name: after.get(name) for name in _AUDITED}
            entry["proposal"] = json.loads(after["proposal"])
            day = after["updated_at"][:10]
            name = f"{change['SequenceNumber']}-{after['status']}.json"
            bucket.put_object(
                Bucket=os.environ["AUDIT_BUCKET"],
                Key=f"changes/date={day}/{after['id']}/{name}",
                Body=json.dumps(entry).encode(),
                ContentType="application/json",
            )


def _store() -> Proposals:
    return Proposals(boto3.resource("dynamodb").Table(os.environ["PROPOSALS_TABLE"]))
