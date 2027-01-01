"""The MCP server and its tools. How it is reached lives in cli.py and http.py."""

from collections.abc import Callable
from datetime import date
from typing import Annotated, Any, TypedDict

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, Field

from . import briefs, call_notes, changes, crm, deal_desk, pipeline, renewals, telemetry
from .auth import AuthError
from .client import SalesforceClient, SalesforceError
from .config import ConfigError
from .llm import Model, ModelError

INSTRUCTIONS = (
    "Read-only access to Salesforce accounts, contacts and opportunities. "
    "Find the account first, then use its Id to list contacts or opportunities. "
    "To see which deals need attention, use review_pipeline. "
    "For contracts about to end, use review_renewals. "
    "Before a meeting, use prepare_meeting."
)
PROPOSALS = (
    " To change an opportunity, use propose_update. A person approves it in Slack before anything "
    "is written, so say it was proposed, not done."
)
CALL_NOTES = (
    " When someone gives you the notes of a call, send them whole to propose_from_notes instead of "
    "working out the changes yourself."
)
DEAL_NOTES = (
    " For the internal note of a deal, use draft_deal_note. It waits for approval too, and "
    "is saved in Salesforce after it."
)
WITH_MODEL = frozenset({"call_notes", "deal_notes"})
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

Limit = Annotated[int, Field(ge=1, le=crm.MAX_ROWS, description="Most records to return")]


def build_server(
    connect: Callable[[], SalesforceClient],
    rules: pipeline.Rules | None = None,
    workflow: changes.Workflow | None = None,
    model: Model | None = None,
    renewal_rules: renewals.Rules | None = None,
    offers: frozenset[str] = WITH_MODEL,
    person: Callable[[], str] | None = None,
    **options: Any,
) -> MCPServer:
    """Without a workflow to approve changes, the server can only read.

    `person` says who is asking. By default it is the one who signed in.
    With a model too, it has the tools named in `offers`, that read or write with it.
    """
    rules = rules or pipeline.Rules()
    person = person or _person
    renewal_rules = renewal_rules or renewals.Rules()
    instructions = INSTRUCTIONS + (PROPOSALS if workflow else "")
    offers = offers if workflow and model else frozenset()
    instructions += CALL_NOTES if "call_notes" in offers else ""
    instructions += DEAL_NOTES if "deal_notes" in offers else ""
    server = MCPServer("salesforce-fde", instructions=instructions, **options)

    def read(question: Callable[..., Any], **arguments) -> Any:
        try:
            with telemetry.operation(f"tool.{question.__name__}"):
                return question(connect(), **arguments)
        except (AuthError, ConfigError, SalesforceError, ValueError) as error:
            raise ToolError(str(error)) from error

    @server.tool(annotations=READ_ONLY)
    def search_accounts(
        name: Annotated[str, Field(description="Any part of the account name")],
        limit: Limit = 20,
    ) -> list[dict]:
        """Find accounts by name."""
        return read(crm.search_accounts, name=name, limit=limit)

    @server.tool(annotations=READ_ONLY)
    def list_contacts(
        account_id: Annotated[str, Field(description="Account Id from search_accounts")],
        limit: Limit = 50,
    ) -> list[dict]:
        """List the people on an account, with title, email and phone."""
        return read(crm.list_contacts, account_id=account_id, limit=limit)

    @server.tool(annotations=READ_ONLY)
    def list_opportunities(
        account_id: Annotated[str | None, Field(description="Only this account")] = None,
        owner: Annotated[str | None, Field(description="Any part of the owner's name")] = None,
        stage: Annotated[str | None, Field(description="Exact stage name")] = None,
        closing_before: Annotated[
            date | None, Field(description="Close date earlier than this day, YYYY-MM-DD")
        ] = None,
        idle_days: Annotated[
            int | None, Field(ge=1, description="No activity in the last N days")
        ] = None,
        include_closed: Annotated[bool, Field(description="Include won and lost deals")] = False,
        limit: Limit = 50,
    ) -> list[dict]:
        """List opportunities, soonest close date first. Open deals only by default."""
        return read(
            crm.list_opportunities,
            account_id=account_id,
            owner=owner,
            stage=stage,
            closing_before=closing_before,
            idle_days=idle_days,
            include_closed=include_closed,
            limit=limit,
        )

    @server.tool(annotations=READ_ONLY)
    def review_pipeline(
        owner: Annotated[str | None, Field(description="Any part of the owner's name")] = None,
        idle_days: Annotated[
            int, Field(ge=1, description="Days without activity before a deal is flagged")
        ] = rules.idle_days,
        closing_days: Annotated[
            int, Field(ge=1, description="A deal closing within this many days needs a next step")
        ] = rules.closing_days,
        limit: Limit = 50,
    ) -> pipeline.Report:
        """Check every open deal and return the ones that need attention, with the reasons.

        The totals count every flagged deal, even when `limit` returns fewer.
        """
        chosen = pipeline.Rules(idle_days=idle_days, closing_days=closing_days)
        report = read(pipeline.review, rules=chosen, owner=owner)
        return {**report, "deals": report["deals"][:limit]}

    @server.tool(annotations=READ_ONLY)
    def review_renewals(
        owner: Annotated[str | None, Field(description="Any part of the contract owner's name")] = (
            None
        ),
        days_ahead: Annotated[
            int, Field(ge=1, le=365, description="Contracts that end within this many days")
        ] = renewal_rules.days_ahead,
        idle_days: Annotated[
            int, Field(ge=1, description="Days without activity before a renewal is at risk")
        ] = renewal_rules.idle_days,
        limit: Limit = 50,
    ) -> renewals.Report:
        """Check the contracts about to end and return the ones at risk, with the reasons.

        The totals count every contract at risk, even when `limit` returns fewer.
        """
        chosen = renewals.Rules(days_ahead=days_ahead, idle_days=idle_days)
        report = read(renewals.review, rules=chosen, owner=owner)
        return {**report, "contracts": report["contracts"][:limit]}

    @server.tool(annotations=READ_ONLY)
    def list_meetings(
        start: Annotated[AwareDatetime, Field(description="From this moment, with time zone")],
        end: Annotated[AwareDatetime, Field(description="Up to this moment, with time zone")],
        limit: Limit = 50,
    ) -> list[dict]:
        """List the meetings about an account, soonest first. Times come back in UTC."""
        return read(crm.list_meetings, start=start, end=end, limit=limit)

    @server.tool(annotations=READ_ONLY)
    def prepare_meeting(
        account_id: Annotated[str, Field(description="Account Id")],
    ) -> briefs.Brief:
        """Everything to know before talking to an account: people, open deals and open tasks."""
        return read(briefs.prepare, account_id=account_id, rules=rules)

    if workflow:
        _add_changes(server, connect, workflow, person)
        if "call_notes" in offers:
            _add_call_notes(server, connect, workflow, model, person)
        if "deal_notes" in offers:
            _add_deal_notes(server, connect, workflow, model, rules, person)
    return server


class Proposed(TypedDict):
    id: str
    status: str
    opportunity: str
    changes: list[changes.Change]


def _add_changes(
    server: MCPServer,
    connect: Callable[[], SalesforceClient],
    workflow: changes.Workflow,
    person: Callable[[], str],
) -> None:
    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
    def propose_update(
        opportunity_id: Annotated[str, Field(description="Opportunity Id")],
        reason: Annotated[
            str, Field(max_length=500, description="Why, in one sentence the approver can check")
        ],
        stage: Annotated[str | None, Field(max_length=255, description="New stage")] = None,
        next_step: Annotated[str | None, Field(max_length=255, description="New next step")] = None,
        close_date: Annotated[date | None, Field(description="New close date, YYYY-MM-DD")] = None,
        amount: Annotated[float | None, Field(ge=0, description="New amount")] = None,
    ) -> Proposed:
        """Ask for a change to an open opportunity. It is written only if a person approves it.

        Send only the fields that change. Returns an id to follow with proposal_status.
        """
        try:
            with telemetry.operation("tool.propose_update") as record:
                proposal = changes.propose(
                    connect(),
                    opportunity_id,
                    reason=reason,
                    requested_by=person(),
                    stage=stage,
                    next_step=next_step,
                    close_date=close_date,
                    amount=amount,
                )
                record["proposal_id"] = proposal["id"]
                workflow.start(proposal)
        except (AuthError, ConfigError, SalesforceError, ValueError) as error:
            raise ToolError(str(error)) from error
        return _proposed(proposal)

    @server.tool(annotations=READ_ONLY)
    def proposal_status(
        proposal_id: Annotated[str, Field(description="Id returned by propose_update")],
    ) -> str:
        """How a proposal is going: in progress, applied, rejected, expired or failed."""
        try:
            with telemetry.operation("tool.proposal_status", proposal_id=proposal_id):
                return workflow.status(proposal_id)
        except ValueError as error:
            raise ToolError(str(error)) from error


class FromNotes(Proposed):
    left_out: Annotated[list[str], Field(description="What was read but not proposed, and why")]


def _add_call_notes(
    server: MCPServer,
    connect: Callable[[], SalesforceClient],
    workflow: changes.Workflow,
    model: Model,
    person: Callable[[], str],
) -> None:
    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
    def propose_from_notes(
        opportunity_id: Annotated[str, Field(description="Opportunity Id")],
        notes: Annotated[
            str,
            Field(
                min_length=1,
                max_length=call_notes.MOST_TEXT,
                description="The notes or transcript of the call, complete and unedited",
            ),
        ],
    ) -> FromNotes:
        """Read the notes of a call and propose what they change in an open opportunity.

        Each change carries the sentence that supports it. It is written only if a person
        approves it. Tell the user what was left out.
        """
        try:
            with telemetry.operation("tool.propose_from_notes") as record:
                reading = call_notes.propose(connect(), model, opportunity_id, notes, person())
                proposal = reading["proposal"]
                record["proposal_id"] = proposal["id"]
                record["left_out"] = len(reading["left_out"])
                workflow.start(proposal)
        except (AuthError, ConfigError, ModelError, SalesforceError, ValueError) as error:
            raise ToolError(str(error)) from error
        return {**_proposed(proposal), "left_out": reading["left_out"]}


class Drafted(Proposed):
    note: str


def _add_deal_notes(
    server: MCPServer,
    connect: Callable[[], SalesforceClient],
    workflow: changes.Workflow,
    model: Model,
    rules: pipeline.Rules,
    person: Callable[[], str],
) -> None:
    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
    def draft_deal_note(
        opportunity_id: Annotated[str, Field(description="Opportunity Id")],
    ) -> Drafted:
        """Write the internal note of an open deal: terms, discount, people, risks and what is
        missing, each with its field in Salesforce. It is saved only if a person approves it.
        """
        try:
            with telemetry.operation("tool.draft_deal_note") as record:
                proposal = deal_desk.draft(connect(), model, opportunity_id, person(), rules)
                record["proposal_id"] = proposal["id"]
                workflow.start(proposal)
        except (AuthError, ConfigError, ModelError, SalesforceError, ValueError) as error:
            raise ToolError(str(error)) from error
        return {**_proposed(proposal), "note": proposal["note"]["body"]}


def _proposed(proposal: changes.Proposal) -> Proposed:
    return {
        "id": proposal["id"],
        "status": "waiting for approval",
        "opportunity": proposal["opportunity"],
        "changes": proposal["changes"],
    }


def _person() -> str:
    token = get_access_token()
    return (token and token.subject) or "unknown"
