"""Where a proposal waits, the Slack message people decide on, and the record of who decided."""

import json
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs

from botocore.exceptions import ClientError

from .changes import FIELDS, Proposal
from .prospects import NAMES
from .slack import Slack, escape

MOST_NOTE = 2_600  # characters, Slack shows 3,000 in a block
MOST_QUOTED = 1_500
MOST_SOURCES = 1_900  # the values to write go above them
KEEP_DAYS = 90  # the archive in S3 keeps them longer
ENDINGS = {
    "approved": "Approved, being applied",
    "applied": "Applied in Salesforce",
    "rejected": "Rejected",
    "expired": "Expired, nobody decided in time",
    "failed": "Could not be applied",
}


class AlreadyDecided(Exception):
    def __init__(self, item: dict):
        super().__init__(ENDINGS.get(item.get("status", ""), "This proposal is gone"))
        self.item = item


class Proposals:
    """DynamoDB table with one item per proposal. `status` only moves forward."""

    def __init__(self, table: Any):
        self._table = table

    def open(self, proposal: Proposal, task_token: str, requester: str) -> dict:
        """A retry replaces the token and keeps the message that was already posted."""
        values = {
            "status": "pending",
            "proposal": json.dumps(proposal),
            "requester": requester,
            "task_token": task_token,
            "updated_at": _now(),
            "expires_at": int(time.time()) + KEEP_DAYS * 86400,
        }
        opened = self._table.update_item(
            Key={"id": proposal["id"]},
            UpdateExpression="SET " + ", ".join(f"#{name} = :{name}" for name in values),
            ConditionExpression="attribute_not_exists(id) OR #status = :status",
            ExpressionAttributeNames={f"#{name}": name for name in values},
            ExpressionAttributeValues={f":{name}": value for name, value in values.items()},
            ReturnValues="ALL_NEW",
        )
        return opened["Attributes"]

    def get(self, proposal_id: str) -> dict:
        found = self._table.get_item(Key={"id": proposal_id}, ConsistentRead=True)
        return found.get("Item", {})

    def remember_message(self, proposal_id: str, channel: str, ts: str) -> None:
        self._table.update_item(
            Key={"id": proposal_id},
            UpdateExpression="SET message_channel = :channel, message_ts = :ts",
            ExpressionAttributeValues={":channel": channel, ":ts": ts},
        )

    def decide(self, proposal_id: str, status: str, by: str) -> dict:
        """The first decision wins, even when two people click at once."""
        return self._move(proposal_id, "pending", status, decided_by=by)

    def finish(self, proposal_id: str, status: str, detail: str) -> dict:
        return self._move(proposal_id, "approved", status, detail=detail)

    def end(self, proposal_id: str, status: str) -> str:
        """Close one that stopped before its time, and return how it stands. Nothing moves one
        that already ended, and a decision that arrived first beats the end of the wait."""
        item = self.get(proposal_id)
        before = item.get("status")
        open_to = ("pending", "approved") if status == "failed" else ("pending",)
        if before not in open_to:
            return before or status  # it was never saved when asking failed before that
        try:
            return self._move(proposal_id, before, status)["status"]
        except AlreadyDecided as error:
            if status == "failed" and error.item["status"] == "approved":
                return self._move(proposal_id, "approved", status)["status"]
            return error.item["status"]

    def _move(self, proposal_id: str, before: str, after: str, **fields: str) -> dict:
        fields["updated_at"] = _now()
        sets = ", ".join(f"{name} = :{name}" for name in fields)
        try:
            changed = self._table.update_item(
                Key={"id": proposal_id},
                UpdateExpression=f"SET #status = :after, {sets}",
                ConditionExpression="#status = :before",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":before": before,
                    ":after": after,
                    **{f":{name}": value for name, value in fields.items()},
                },
                ReturnValues="ALL_NEW",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            raise AlreadyDecided(self.get(proposal_id)) from None
        return changed["Attributes"]


def ask(store: Proposals, slack: Slack, channel: str, event: dict, requester: str) -> None:
    proposal: Proposal = event["proposal"]
    if "message_ts" in store.open(proposal, event["task_token"], requester):
        return
    text = describe(proposal, requester)
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": text[:3000]}},
        {
            "type": "actions",
            "elements": [
                _button("Approve", "approved", "primary", proposal["id"]),
                _button("Reject", "rejected", "danger", proposal["id"]),
            ],
        },
    ]
    store.remember_message(proposal["id"], *slack.post(channel, text, blocks))


def report(store: Proposals, slack: Slack, proposal_id: str) -> None:
    """Swap the buttons for the outcome."""
    item = store.get(proposal_id)
    if "message_ts" not in item:  # it failed before anyone was asked
        return
    lines = [describe(json.loads(item["proposal"]), item["requester"]), ""]
    lines.append(f"*{ENDINGS[item['status']]}*")
    if item.get("detail"):
        lines.append(escape(item["detail"]))
    if item.get("decided_by"):
        lines.append(f"Decided by <@{item['decided_by']}>")
    slack.update(item["message_channel"], item["message_ts"], "\n".join(lines))


def describe(proposal: Proposal, requester: str) -> str:
    title = ", ".join(filter(None, (proposal["opportunity"], proposal["account"])))
    if "note" in proposal:
        body = escape(proposal["note"]["body"])
        cut = (
            body
            if len(body) <= MOST_NOTE
            else f"{body[:MOST_NOTE]}…\n(cut here, it is saved whole)"
        )
        return f"*Note for {escape(title)}*\n{cut}\nAsked by {escape(requester)}"
    if "record" in proposal:
        return _describe_record(proposal, title, requester)
    lines = [f"*Change to {escape(title)}*"]
    for change in proposal["changes"]:
        before = "empty" if change["before"] in (None, "") else _value(change["before"])
        name = {**FIELDS, **NAMES}.get(change["field"], change["field"])
        lines.append(f"• {name}: {before} → {_value(change['after'])}")
    if "case" in proposal:
        lines.append(escape(proposal["case"]["comment"][:MOST_NOTE]))
    if "prospect" in proposal:
        # The lines are of a stranger, so each one is quoted.
        said = "\n".join(f"> {escape(line)}" for line in proposal["prospect"]["lines"])
        lines.append(said if len(said) <= MOST_SOURCES else f"{said[:MOST_SOURCES]}…\n(cut here)")
    lines += [f"Why: {escape(proposal['reason'])}", f"Asked by {escape(requester)}"]
    return "\n".join(lines)


def _describe_record(proposal: Proposal, title: str, requester: str) -> str:
    values = proposal["record"]["values"]
    kind = {"Task": "Email to log", "Case": "New case"}[proposal["record"]["table"]]
    body = escape(values["Description"])
    if len(body) > MOST_QUOTED:
        body = f"{body[:MOST_QUOTED]}…\n(cut here, it is saved whole)"
    # Every line of the customer is quoted, so none of them looks like part of this message.
    quoted = "\n".join(f"> {line}" for line in body.split("\n"))
    return "\n".join(
        [
            f"*{kind} for {escape(title)}*",
            f"• Subject: {escape(values['Subject'])}",
            f"Why: {escape(proposal['reason'])}",
            f"Asked by {escape(requester)}",
            quoted,
        ]
    )


def read_click(body: str) -> dict | None:
    """The button someone pressed, or None for any other kind of Slack request."""
    payload = json.loads(parse_qs(body).get("payload", ["{}"])[0])
    if payload.get("type") != "block_actions":
        return None
    action = payload["actions"][0]
    if action["action_id"] not in ("approved", "rejected"):
        return None
    return {
        "proposal_id": action["value"],
        "status": action["action_id"],
        "user": payload["user"]["id"],
        "reply_to": payload.get("response_url", ""),
    }


def _button(label: str, status: str, style: str, value: str) -> dict:
    text = {"type": "plain_text", "text": label}
    return {"type": "button", "text": text, "action_id": status, "style": style, "value": value}


def _value(value: str | float) -> str:
    return escape(value) if isinstance(value, str) else f"{value:,.0f}"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")
