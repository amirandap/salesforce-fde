"""Start the built image and check that it answers over MCP: python tests/smoke_image.py IMAGE"""

import asyncio
import sys

from mcp import Client, StdioServerParameters


async def main(image: str) -> None:
    server = StdioServerParameters(command="docker", args=["run", "--rm", "-i", image])
    async with Client(server) as client:
        tools = [tool.name for tool in (await client.list_tools()).tools]
        result = await client.call_tool("search_accounts", {"name": "acme"})
    print("tools:", ", ".join(tools))
    # No credentials were passed, so the call has to fail and say which ones are missing.
    if not tools or not result.is_error or "SF_DOMAIN" not in result.content[0].text:
        raise SystemExit("the image did not answer as expected")


asyncio.run(asyncio.wait_for(main(sys.argv[1]), timeout=60))
