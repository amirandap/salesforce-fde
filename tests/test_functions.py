import json

import pytest

from evals.sample_org import SampleOrg
from salesforce_fde import functions
from salesforce_fde.http import JwtVerifier
from salesforce_fde.operating import Operating

from .test_http import ISSUER, SETTINGS, URL, Keys, Salesforce, token


class Saved:
    """A settings table where the team turned everything on."""

    def current(self):
        return Operating(
            briefs_enabled=True,
            briefs_channel="C0BRIEFS01",
            approvals_enabled=True,
            approvals_channel="C0APPROVE1",
            approvers=["U0APPROVER"],
        )


@pytest.fixture
def salesforce(monkeypatch):
    org = Salesforce()
    monkeypatch.setattr(functions, "connect", lambda: org)
    monkeypatch.setattr(functions, "operating_settings", lambda: Saved())
    monkeypatch.setattr(
        functions, "_remote", lambda: (SETTINGS, JwtVerifier(SETTINGS, Keys(SETTINGS.jwks_url)))
    )
    return org


def request(method, path, body=None, **headers):
    """An API Gateway HTTP API event, payload format 2.0."""
    headers = {"host": "crm.example.com", "content-type": "application/json", **headers}
    event = {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": path,
        "rawQueryString": "",
        "headers": {"accept": "application/json, text/event-stream", **headers},
        "requestContext": {
            "stage": "$default",
            "domainName": "crm.example.com",
            "http": {"method": method, "path": path, "sourceIp": "192.0.2.1"},
        },
        "isBase64Encoded": False,
    }
    return functions.mcp({**event, "body": json.dumps(body)} if body else event, None)


CALL = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "search_accounts", "arguments": {"name": "acme"}},
}


def test_serves_one_request_after_another(salesforce):
    for _ in range(3):
        bearer = {"authorization": f"Bearer {token()}", "mcp-protocol-version": "2025-06-18"}
        response = request("POST", "/mcp", CALL, **bearer)
        assert response["statusCode"] == 200
        records = json.loads(response["body"])["result"]["structuredContent"]["result"]
        assert records[0]["Name"] == "Acme"
    assert len(salesforce.queries) == 3


def test_checks_the_token_even_behind_api_gateway(salesforce):
    assert request("POST", "/mcp", CALL)["statusCode"] == 401
    assert salesforce.queries == []


def test_publishes_where_to_sign_in(salesforce):
    response = request("GET", "/.well-known/oauth-protected-resource/mcp")
    body = json.loads(response["body"])
    assert (body["resource"], body["authorization_servers"]) == (URL, [ISSUER])


class Queue:
    def __init__(self):
        self.sent = []

    def send_message(self, **message):
        self.sent.append(message)


def test_jobs_run_from_the_queue(aws, monkeypatch):
    queue = Queue()
    monkeypatch.setattr(functions.boto3, "client", lambda name: queue)
    monkeypatch.setattr(functions, "connect", SampleOrg)
    monkeypatch.setenv("SLACK_TOKEN", "token")
    monkeypatch.setattr(functions, "operating_settings", lambda: Saved())
    monkeypatch.setenv("JOBS_QUEUE_URL", "https://sqs.example.com/jobs.fifo")
    job = {"job": "find_meetings", "scheduled_at": "2026-12-29T13:00:00Z"}
    job["every_minutes"] = 15
    functions.jobs({"Records": [{"body": json.dumps(job)}]}, None)
    [sent] = queue.sent
    assert sent["MessageGroupId"] == "00U000000000001AAA"
    assert json.loads(sent["MessageBody"])["job"] == "meeting_brief"
