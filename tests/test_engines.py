"""The same cases on the two engines, with the real Step Functions and Temporal behind them.

They need what `docker compose --profile test up --wait` starts, and are skipped without it. CI
sets TEST_ENGINES, and there they cannot be skipped.
"""

import asyncio
import hashlib
import hmac
import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

import boto3
import pytest

from salesforce_fde import change_functions, functions
from salesforce_fde.aws import operating_settings
from salesforce_fde.engine import engine
from salesforce_fde.slack import SlackError

from .conftest import _table
from .test_changes import DEAL, SIGNING, Org, Slack, propose

temporal = pytest.importorskip("salesforce_fde.temporal.client")
from salesforce_fde.temporal import worker  # noqa: E402

HERE = Path(__file__).parent
DYNAMODB, STEPS, TEMPORAL, FUNCTIONS = 8000, 8083, 7233, 9101
KEY = "5e" * 32  # for these tests, and for the histories saved with them


def _listens(port):
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


pytestmark = pytest.mark.skipif(
    "TEST_ENGINES" not in os.environ and not all(map(_listens, (DYNAMODB, STEPS, TEMPORAL))),
    reason="start the engines with docker compose --profile test up --wait",
)


class Functions(BaseHTTPRequestHandler):
    """Step Functions calls Lambda. Here it finds the same functions."""

    def do_POST(self):
        if self.headers.get("Transfer-Encoding") == "chunked":
            body = b""
            while size := int(self.rfile.readline(), 16):
                body += self.rfile.read(size)
                self.rfile.readline()
            self.rfile.readline()
        else:
            body = self.rfile.read(int(self.headers["Content-Length"]))
        name = "writer" if "writer" in self.path else "approvals"
        try:
            answer, failed = getattr(change_functions, name)(json.loads(body), None), False
        except Exception as error:
            answer = {"errorType": type(error).__name__, "errorMessage": str(error)}
            failed = True
        sent = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(sent)))
        if failed:
            self.send_header("X-Amz-Function-Error", "Unhandled")
        self.end_headers()
        self.wfile.write(sent)

    def log_message(self, *ignored):
        pass


class Workers:
    """The processes of Temporal, in a thread. Each queue starts and stops alone."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.running = {}

    def run(self, work):
        return asyncio.run_coroutine_threadsafe(work, self.loop).result(40)

    def start(self, *queues):
        async def begin(queue):
            process = worker.worker(await temporal.connect(), queue)
            task = asyncio.create_task(process.run())
            return process, task

        for queue in queues:
            self.running[queue] = self.run(begin(queue))

    def stop(self, *queues):
        async def finish(process, task):
            await process.shutdown()
            await task

        for queue in queues or list(self.running):
            self.run(finish(*self.running.pop(queue)))


class World:
    def __init__(self):
        self.org, self.slack, self.replies = Org(), Slack(), []
        self.fail = {"approvals": 0, "writer": 0}

    def propose(self, amount=5):
        return propose(self.org, amount=amount)

    def start(self, proposal, seconds=60):
        engine().workflow(seconds / 3600).start(proposal)
        self.until(lambda: "message_ts" in self.item(proposal))

    def click(self, proposal, status="approved", user="U0APPROVER"):
        button = {"action_id": status, "value": proposal["id"]}
        payload = {"type": "block_actions", "actions": [button], "user": {"id": user}}
        body = urlencode({"payload": json.dumps(payload)})
        sent = str(int(time.time()))
        signed = hmac.new(SIGNING.encode(), f"v0:{sent}:{body}".encode(), hashlib.sha256)
        headers = {"x-slack-request-timestamp": sent}
        headers["x-slack-signature"] = f"v0={signed.hexdigest()}"
        return change_functions.decision({"headers": headers, "body": body}, None)

    def status(self, proposal):
        return engine().workflow(1).status(proposal["id"])

    def end(self, proposal):
        self.until(lambda: self.status(proposal) != "in progress")
        return self.status(proposal), self.item(proposal)["status"]

    def item(self, proposal):
        return change_functions._store().get(proposal["id"])

    @staticmethod
    def until(true, seconds=30):
        for _ in range(seconds * 10):
            if true():
                return
            time.sleep(0.1)
        raise AssertionError("It took too long")


@pytest.fixture
def base(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ENDPOINT_URL_DYNAMODB", f"http://127.0.0.1:{DYNAMODB}")
    monkeypatch.setenv("AWS_ENDPOINT_URL_SFN", f"http://127.0.0.1:{STEPS}")
    monkeypatch.setenv("TEMPORAL_ADDRESS", f"127.0.0.1:{TEMPORAL}")
    monkeypatch.setenv("TEMPORAL_DATA_KEY", KEY)
    monkeypatch.setenv("SLACK_TOKEN", "token")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SIGNING)
    database = boto3.resource("dynamodb")
    for name in ("settings", "proposals", "deliveries", "prospects"):
        monkeypatch.setenv(f"{name.upper()}_TABLE", name)
    for table in database.tables.all():
        table.delete()
    _table(database, "settings", scope="S", version="N")
    _table(database, "proposals", id="S")
    _table(database, "deliveries", id="S")
    _table(database, "prospects", id="S")
    settings = {"approvals_enabled": True, "approvals_channel": "C0APPROVE1"}
    operating_settings().save({**settings, "approvers": ["U0APPROVER", "U0SECOND01"]}, 0, "ana")

    world = World()
    monkeypatch.setattr(change_functions.Slack, "from_env", lambda env: world.slack)
    monkeypatch.setattr(change_functions, "_reply", lambda url, text: world.replies.append(text))
    monkeypatch.setattr(change_functions.SalesforceClient, "from_settings", lambda load: world.org)
    for name in world.fail:
        monkeypatch.setattr(change_functions, name, _failing(world, name))
    return world


def _failing(world, name):
    real = getattr(change_functions, name)

    def function(event, context):
        if world.fail[name]:
            world.fail[name] -= 1
            raise SlackError("Elena Voss", "down")
        return real(event, context)

    return function


@pytest.fixture
def on_aws(base, monkeypatch, request):
    server = ThreadingHTTPServer(("0.0.0.0", FUNCTIONS), Functions)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    request.addfinalizer(server.server_close)
    request.addfinalizer(server.shutdown)
    created = boto3.client("stepfunctions").create_state_machine(
        name=f"approvals-{time.time_ns()}",
        definition=(HERE / "approval_flow.json").read_text(),
        roleArn="arn:aws:iam::123456789012:role/approvals",
    )
    monkeypatch.setenv("CHANGES_WORKFLOW_ARN", created["stateMachineArn"])
    yield base


@pytest.fixture
def on_temporal(base, monkeypatch):
    monkeypatch.setenv("WORKFLOW_ENGINE", "temporal")
    base.workers = Workers()
    base.workers.start("approvals", "jobs", "writer")
    yield base
    base.workers.stop()


@pytest.fixture(params=["on_aws", "on_temporal"])
def world(request):
    return request.getfixturevalue(request.param)


def test_an_approved_change_is_written_once(world):
    proposal = world.propose()
    world.start(proposal)
    world.start(proposal)
    assert world.status(proposal) == "in progress"
    world.click(proposal)
    assert world.end(proposal) == ("applied", "applied")
    assert world.org.updates == [("Opportunity", DEAL, {"Amount": 5})]
    assert len(world.slack.posts) == 1
    assert "*Applied in Salesforce*\nDecided by <@U0APPROVER>" in world.slack.updates[-1][2]
    world.start(proposal)  # after it ended, the same id still changes nothing
    assert len(world.slack.posts) == len(world.org.updates) == 1


def test_a_rejected_change_is_not_written(world):
    proposal = world.propose()
    world.start(proposal)
    world.click(proposal, "rejected")
    assert world.end(proposal) == ("rejected", "rejected")
    assert world.org.updates == []


def test_two_people_clicking_at_once_leave_one_decision(world):
    proposal = world.propose()
    world.start(proposal)
    clicks = [("approved", "U0APPROVER"), ("rejected", "U0SECOND01")] * 3
    with ThreadPoolExecutor(6) as people:
        list(people.map(lambda click: world.click(proposal, *click), clicks))
    ended = world.end(proposal)
    assert ended in [("applied", "applied"), ("rejected", "rejected")]
    assert len(world.org.updates) == (ended[0] == "applied")


def test_nobody_decides_in_time(world):
    proposal = world.propose()
    world.start(proposal, seconds=2)
    assert world.end(proposal) == ("expired", "expired")
    world.click(proposal)
    assert len(world.replies) == 1
    assert world.org.updates == []
    assert "Expired" in world.slack.updates[-1][2]


def test_an_outage_is_tried_again(world):
    world.fail = {"approvals": 1, "writer": 1}
    proposal = world.propose()
    world.start(proposal)
    world.click(proposal)
    assert world.end(proposal) == ("applied", "applied")
    assert (len(world.slack.posts), len(world.org.updates)) == (1, 1)


def test_a_change_that_was_not_written_does_not_look_like_a_success(world):
    proposal = world.propose()
    world.start(proposal)
    world.org.update("Opportunity", DEAL, {"Amount": 7})
    world.click(proposal)
    assert world.end(proposal) == ("failed", "failed")
    assert len(world.org.updates) == 1


def test_an_id_that_never_existed(world):
    with pytest.raises(ValueError, match="No proposal"):
        engine().workflow(1).status("0" * 32)


# Only Temporal has workers that can be off, and keeps the code of a run that is waiting.


def test_nothing_is_lost_while_the_workers_are_off(on_temporal):
    proposal = on_temporal.propose()
    on_temporal.start(proposal)
    on_temporal.workers.stop()
    on_temporal.click(proposal)
    time.sleep(1)
    assert on_temporal.org.updates == []
    on_temporal.workers.start("approvals", "writer")
    assert on_temporal.end(proposal) == ("applied", "applied")


def test_only_the_writer_takes_writes(on_temporal):
    on_temporal.workers.stop("writer")
    proposal = on_temporal.propose()
    on_temporal.start(proposal)
    on_temporal.click(proposal)
    time.sleep(2)
    assert (on_temporal.status(proposal), on_temporal.org.updates) == ("in progress", [])
    on_temporal.workers.start("writer")
    assert on_temporal.end(proposal) == ("applied", "applied")


def _history(world, proposal_id):
    async def fetch():
        client = await temporal.connect()
        return await client.get_workflow_handle(temporal.workflow_id(proposal_id)).fetch_history()

    return world.workers.run(fetch())


def test_temporal_never_sees_the_text(on_temporal):
    on_temporal.fail["approvals"] = 1
    proposal = on_temporal.propose()
    on_temporal.start(proposal)
    on_temporal.click(proposal)
    on_temporal.end(proposal)
    seen = _history(on_temporal, proposal["id"]).to_json()
    assert "binary/aes-gcm" in seen or "YmluYXJ5L2Flcy1nY20=" in seen
    for text in ("Agreed on the call", "Amount", "Elena", DEAL):
        assert text not in seen


def test_a_job_is_tried_again_and_knows_when_it_was_due(on_temporal, monkeypatch):
    ran = []

    def jobs(event, context):
        ran.append(json.loads(event["Records"][0]["body"]))

    monkeypatch.setattr(functions, "jobs", jobs)
    engine().enqueue({"job": "meeting_brief", "event_id": "1"}, "1")
    on_temporal.until(lambda: ran)
    assert ran == [{"job": "meeting_brief", "event_id": "1"}]

    async def trigger():
        await worker.setup()
        await worker.setup()
        client = await temporal.connect()
        names = {found.id async for found in await client.list_schedules()}
        await client.get_schedule_handle("find-cases").trigger()
        return names

    names = on_temporal.workers.run(trigger())
    assert names >= {"pipeline-summary", "renewal-radar", "find-meetings", "find-cases"}
    on_temporal.until(lambda: any(message["job"] == "find_cases" for message in ran))
    found = next(message for message in ran if message["job"] == "find_cases")
    assert found["every_minutes"] == 5
    late = datetime.now(UTC) - datetime.fromisoformat(found["scheduled_at"])
    assert abs(late.total_seconds()) < 300
