"""The MCP server and its tools. How it is reached lives in cli.py and http.py."""

from collections.abc import Callable
from datetime import date
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, Field

from . import briefs, crm, pipeline
from .auth import AuthError
from .client import SalesforceClient, SalesforceError
from .config import ConfigError

INSTRUCTIONS = (
    "Read-only access to Salesforce accounts, contacts and opportunities. "
    "Find the account first, then use its Id to list contacts or opportunities. "
    "To see which deals need attention, use review_pipeline. "
    "Before a meeting, use prepare_meeting."
)
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

Limit = Annotated[int, Field(ge=1, le=crm.MAX_ROWS, description="Most records to return")]


def build_server(
    connect: Callable[[], SalesforceClient],
    rules: pipeline.Rules | None = None,
    **options: Any,
) -> MCPServer:
    rules = rules or pipeline.Rules()
    server = MCPServer("salesforce-fde", instructions=INSTRUCTIONS, **options)

    def read(question: Callable[..., Any], **arguments) -> Any:
        try:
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

    return server
