"""Start the built image and check both ways of reaching it: python tests/smoke_image.py IMAGE"""

import asyncio
import subprocess
import sys
import time

import httpx
from mcp import Client, StdioServerParameters

REMOTE = {
    "MCP_RESOURCE_URL": "http://localhost:8000/mcp",
    "MCP_ISSUER": "https://login.example.com",
    "MCP_SCOPE": "crm/read",
}


async def check_stdio(image: str) -> None:
    server = StdioServerParameters(command="docker", args=["run", "--rm", "-i", image])
    async with Client(server) as client:
        tools = [tool.name for tool in (await client.list_tools()).tools]
        result = await client.call_tool("search_accounts", {"name": "acme"})
    print("stdio tools:", ", ".join(tools))
    # No credentials were passed, so the call has to fail and say which ones are missing.
    if not tools or not result.is_error or "SF_DOMAIN" not in result.content[0].text:
        raise SystemExit("the image did not answer over stdio as expected")


def check_http(image: str) -> None:
    variables = [part for item in REMOTE.items() for part in ("-e", "=".join(item))]
    command = ["docker", "run", "--rm", "-d", "-p", "127.0.0.1:8000:8000", *variables, image]
    container = subprocess.check_output([*command, "http", "--host", "0.0.0.0"], text=True).strip()
    try:
        for _ in range(30):
            try:
                status = httpx.post(
                    REMOTE["MCP_RESOURCE_URL"], json={}, trust_env=False
                ).status_code
                break
            except httpx.TransportError:
                time.sleep(0.5)
        else:
            raise SystemExit("the image never answered over HTTP")
    finally:
        subprocess.run(["docker", "stop", "-t", "2", container], check=True, capture_output=True)
    print("http without a token:", status)
    if status != 401:
        raise SystemExit("the image answered a request that had no token")


image = sys.argv[1]
asyncio.run(asyncio.wait_for(check_stdio(image), timeout=60))
check_http(image)
