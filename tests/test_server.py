import asyncio

import pytest
from mcp import Client

from salesforce_fde.client import SalesforceError
from salesforce_fde.config import Settings
from salesforce_fde.server import build_server


class OneAccount:
    def query(self, soql):
        yield {"Id": "001000000000001AAA", "Name": "Acme", "Owner": {"Name": "Ana"}}


class Broken:
    def query(self, soql):
        raise SalesforceError("403: API_DISABLED_FOR_ORG")


def call(connect, tool, arguments):
    async def run():
        async with Client(build_server(connect)) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(run())


def test_every_tool_is_marked_read_only():
    async def run():
        async with Client(build_server(OneAccount)) as client:
            return (await client.list_tools()).tools

    tools = asyncio.run(run())
    assert {t.name for t in tools} == {
        "search_accounts",
        "list_contacts",
        "list_opportunities",
        "review_pipeline",
        "review_renewals",
        "list_meetings",
        "prepare_meeting",
    }
    assert all(t.annotations.read_only_hint for t in tools)


def test_returns_records():
    result = call(OneAccount, "search_accounts", {"name": "acme"})
    assert not result.is_error
    assert result.structured_content["result"] == [
        {"Id": "001000000000001AAA", "Name": "Acme", "Owner": "Ana"}
    ]


@pytest.mark.parametrize(
    ("connect", "tool", "arguments", "message"),
    [
        (Broken, "search_accounts", {"name": "acme"}, "API_DISABLED_FOR_ORG"),
        (lambda: Settings.from_env({}), "search_accounts", {"name": "acme"}, "SF_DOMAIN"),
        (OneAccount, "list_contacts", {"account_id": "nope"}, "record id"),
        (OneAccount, "search_accounts", {"name": "acme", "limit": 5000}, "200"),
    ],
)
def test_the_assistant_sees_why_a_call_failed(connect, tool, arguments, message):
    result = call(connect, tool, arguments)
    assert result.is_error
    assert message in result.content[0].text
