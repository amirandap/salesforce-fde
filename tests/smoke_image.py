"""Start the built image and check every way of running it: python tests/smoke_image.py IMAGE"""

import asyncio
import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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


def check_lambda(image: str) -> None:
    """Play the part of the Lambda service: hand over one event and wait for the answer."""
    context = {"stage": "$default", "http": {"method": "POST", "path": "/mcp", "sourceIp": "::1"}}
    event = {"version": "2.0", "rawPath": "/mcp", "rawQueryString": "", "body": "{}"}
    event |= {"headers": {"host": "localhost:8000"}, "requestContext": context}
    answers, answered = [], threading.Event()

    class Runtime(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if answered.is_set():
                self.send_response(410)
                self.send_header("Content-Length", "0")
                return self.end_headers()
            body = json.dumps(event).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")  # the client crashes without it
            self.send_header("Lambda-Runtime-Aws-Request-Id", "1")
            self.send_header("Lambda-Runtime-Deadline-Ms", str(int(time.time() * 1000) + 30000))
            self.send_header(
                "Lambda-Runtime-Invoked-Function-Arn",
                "arn:aws:lambda:us-east-1:111122223333:function:smoke",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            answers.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            answered.set()

        def log_message(self, *_):
            pass

    runtime = ThreadingHTTPServer(("127.0.0.1", 9001), Runtime)
    threading.Thread(target=runtime.serve_forever, daemon=True).start()
    variables = {**REMOTE, "AWS_LAMBDA_RUNTIME_API": "127.0.0.1:9001"}
    options = [part for item in variables.items() for part in ("-e", "=".join(item))]
    options += ["--network", "host", "--read-only", "--entrypoint", "python"]
    command = ["-m", "awslambdaric", "salesforce_fde.functions.mcp"]
    function = subprocess.Popen(
        ["docker", "run", "--rm", *options, image, *command], stdout=subprocess.DEVNULL
    )
    try:
        if not answered.wait(30):
            raise SystemExit("the image never answered as a Lambda function")
    finally:
        function.terminate()
        function.wait(15)
    print("lambda without a token:", answers[0].get("statusCode", answers[0]))
    if answers[0].get("statusCode") != 401:
        raise SystemExit("the function answered a request that had no token")


def check_settings_page(image: str) -> None:
    """The page travels inside the package, so a wrong build would leave it out."""
    code = (
        "from salesforce_fde.settings_page import handler\n"
        "for name in ('', '/app.js', '/app.css'):\n"
        "    event = {'rawPath': '/settings' + name}\n"
        "    event['requestContext'] = {'http': {'method': 'GET'}}\n"
        "    print(handler(event, None)['statusCode'])\n"
    )
    command = ["docker", "run", "--rm", "-e", "SIGN_IN_URL=https://login.example.com"]
    command += ["--entrypoint", "python", image, "-c", code]
    statuses = subprocess.check_output(command, text=True).split()
    print("settings page:", *statuses)
    if statuses != ["200"] * 3:
        raise SystemExit("the settings page is not complete in the image")


image = sys.argv[1]
asyncio.run(asyncio.wait_for(check_stdio(image), timeout=60))
check_http(image)
check_settings_page(image)
check_lambda(image)
