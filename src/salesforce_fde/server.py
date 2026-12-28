"""MCP server over stdio, for local use with any MCP client."""

from collections.abc import Callable
from datetime import date
from functools import lru_cache
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import crm
from .auth import AuthError
from .client import SalesforceClient, SalesforceError
from .config import ConfigError, Settings

INSTRUCTIONS = (
    "Read-only access to Salesforce accounts, contacts and opportunities. "
    "Find the account first, then use its Id to list contacts or opportunities."
)
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

Limit = Annotated[int, Field(ge=1, le=crm.MAX_ROWS, description="Most records to return")]


def build_server(connect: Callable[[], SalesforceClient]) -> MCPServer:
    server = MCPServer("salesforce-fde", instructions=INSTRUCTIONS)

    def read(question: Callable[..., list[dict]], **arguments) -> list[dict]:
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

    return server


@lru_cache(maxsize=1)
def _connect() -> SalesforceClient:
    return SalesforceClient.from_settings(Settings.from_env())


def main() -> None:
    build_server(_connect).run("stdio")


if __name__ == "__main__":
    main()
