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
    monkeypatch.setenv("CHANGES_WORKFLOW_ARN", "arn")
    job = {"job": "find_meetings", "scheduled_at": "2026-12-29T13:00:00Z"}
    job["every_minutes"] = 15
    functions.jobs({"Records": [{"body": json.dumps(job)}]}, None)
    [sent] = queue.sent
    assert sent["MessageGroupId"] == "00U000000000001AAA"
    assert json.loads(sent["MessageBody"])["job"] == "meeting_brief"


def test_an_email_gets_the_model_and_the_workflow(aws, monkeypatch):
    class Chosen(Saved):
        def current(self):
            more = {"emails_enabled": True, "emails_channel": "C0EMAILS01"}
            return super().current().model_copy(update=more)

    ran = []
    monkeypatch.setattr(functions, "operating_settings", Chosen)
    monkeypatch.setattr(functions, "connect", SampleOrg)
    monkeypatch.setattr(functions.Bedrock, "from_env", lambda env: "the model")
    monkeypatch.setattr(functions.Jobs, "run", lambda jobs, message: ran.append(jobs))
    for name in ("SLACK_TOKEN", "JOBS_QUEUE_URL", "CHANGES_WORKFLOW_ARN"):
        monkeypatch.setenv(name, "x")
    functions.jobs({"Records": [{"body": '{"job": "customer_email", "mail": {}}'}]}, None)
    assert ran[0].model == "the model" and ran[0].workflow


@pytest.mark.parametrize("enabled", [True, False])
def test_call_notes_are_offered_only_when_turned_on(salesforce, monkeypatch, enabled):
    class Chosen(Saved):
        def current(self):
            return super().current().model_copy(update={"call_notes_enabled": enabled})

    monkeypatch.setattr(functions, "operating_settings", Chosen)
    monkeypatch.setattr(functions.Bedrock, "from_env", lambda env: object())
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv(
        "CHANGES_WORKFLOW_ARN", "arn:aws:states:us-east-1:111122223333:stateMachine:changes"
    )
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    bearer = {"authorization": f"Bearer {token()}", "mcp-protocol-version": "2025-06-18"}
    response = json.loads(request("POST", "/mcp", listing, **bearer)["body"])
    tools = {tool["name"] for tool in response["result"]["tools"]}
    assert "propose_update" in tools
    assert ("propose_from_notes" in tools) is enabled


def test_the_text_of_an_error_stays_out_of_the_logs(salesforce, caplog):
    salesforce.query = lambda soql: (_ for _ in ()).throw(ValueError("Elena Voss is closed"))
    bearer = {"authorization": f"Bearer {token()}", "mcp-protocol-version": "2025-06-18"}
    assert "Elena Voss" in request("POST", "/mcp", CALL, **bearer)["body"]
    assert "Elena Voss" not in caplog.text
