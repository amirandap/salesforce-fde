"""Changes to an opportunity: proposed by an assistant, applied only after a person approves."""

import json
import re
import uuid
from datetime import date
from typing import Any, NotRequired, TypedDict

from . import crm
from .client import SalesforceClient, SalesforceError

# The only fields that can change, with the name people know them by.
FIELDS = {
    "StageName": "Stage",
    "NextStep": "Next step",
    "CloseDate": "Close date",
    "Amount": "Amount",
}


class Change(TypedDict):
    field: str
    before: str | float | None
    after: str | float


class Note(TypedDict):
    body: str
    seen: str


class CaseWork(TypedDict):
    queue_id: str
    owner_id: str
    comment: str


class Proposal(TypedDict):
    id: str
    opportunity_id: str
    opportunity: str
    account: str | None
    changes: list[Change]
    reason: str
    requested_by: str
    source: str
    amount: NotRequired[float | None]  # of the deal, to know who can approve it
    discount: NotRequired[float | None]
    note: NotRequired[Note]  # to save a note instead of changing fields
    case: NotRequired[CaseWork]  # when it is about a case, and opportunity_id is its Id


def propose(
    client: SalesforceClient,
    opportunity_id: str,
    reason: str,
    requested_by: str,
    stage: str | None = None,
    next_step: str | None = None,
    close_date: date | None = None,
    amount: float | None = None,
    source: str = "assistant",
) -> Proposal:
    """Compare what is asked with what Salesforce has now. Nothing is written.

    `source` is who worked out the change: the assistant, or a prompt of this project.
    """
    if not reason.strip():
        raise ValueError("reason cannot be empty, the approver reads it")
    wanted = {
        "StageName": stage and stage.strip(),
        "NextStep": next_step and next_step.strip(),
        "CloseDate": close_date and close_date.isoformat(),
        "Amount": amount,
    }
    deal = crm.get_opportunity(client, opportunity_id)
    if deal["IsClosed"]:
        raise ValueError(f"{deal['Name']} is closed")
    changes: list[Change] = [
        {"field": field, "before": deal[field], "after": value}
        for field, value in wanted.items()
        if value not in (None, "") and value != deal[field]
    ]
    if not changes:
        raise ValueError("Nothing to change, Salesforce already has these values")
    return {
        "id": uuid.uuid4().hex,
        "opportunity_id": deal["Id"],
        "opportunity": deal["Name"],
        "account": deal["Account"],
        "changes": changes,
        "reason": reason.strip(),
        "requested_by": requested_by,
        "source": source,
        "amount": max(filter(None, (deal["Amount"], amount)), default=None),
    }


def apply(client: SalesforceClient, proposal: Proposal) -> tuple[str, str]:
    """Write an approved proposal. Returns how it ended and why.

    Safe to repeat: when the values are already there, a previous try wrote them. An error that
    may pass is raised, so the workflow tries again.
    """
    changes = proposal["changes"]
    if unknown := {change["field"] for change in changes} - FIELDS.keys():
        raise ValueError(f"Fields that cannot be changed: {', '.join(sorted(unknown))}")
    try:
        deal = crm.get_opportunity(client, proposal["opportunity_id"])
        if all(deal[change["field"]] == change["after"] for change in changes):
            return "applied", ""
        moved = [FIELDS[c["field"]] for c in changes if deal[c["field"]] != c["before"]]
        if moved:
            return "failed", f"{', '.join(moved)} changed in Salesforce after this was proposed"
        values = {change["field"]: change["after"] for change in changes}
        client.update("Opportunity", deal["Id"], values)
    except SalesforceError as error:
        if error.status in (400, 403, 404):  # a rule or a permission, trying again is no use
            return "failed", f"Salesforce refused: {error}"
        raise
    return "applied", ""


class Workflow:
    """The Step Functions state machine that waits for a person."""

    def __init__(self, arn: str, steps: Any, approval_hours: int = 24):
        self._arn = arn
        self._steps = steps
        self._wait = approval_hours * 3600

    def start(self, proposal: Proposal) -> None:
        """Once for each id. Starting it again changes nothing, whatever happened to it."""
        try:
            self._steps.start_execution(
                stateMachineArn=self._arn,
                name=proposal["id"],
                input=json.dumps({"proposal": proposal, "wait_seconds": self._wait}),
            )
        except self._steps.exceptions.ExecutionAlreadyExists:
            pass

    def status(self, proposal_id: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{32}", proposal_id):
            raise ValueError("Not a proposal id")
        arn = f"{self._arn.replace(':stateMachine:', ':execution:')}:{proposal_id}"
        try:
            run = self._steps.describe_execution(executionArn=arn)
        except self._steps.exceptions.ExecutionDoesNotExist:
            raise ValueError(f"No proposal with id {proposal_id}") from None
        if run["status"] == "RUNNING":
            return "in progress"
        return json.loads(run["output"])["status"] if run["status"] == "SUCCEEDED" else "failed"
