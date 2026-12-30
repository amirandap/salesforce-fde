import hashlib
import hmac
import json
import time
from datetime import date
from urllib.parse import urlencode

import boto3
import pytest
from botocore.exceptions import ClientError

from evals.sample_org import SampleOrg
from salesforce_fde import approvals, change_functions, changes
from salesforce_fde.aws import operating_settings
from salesforce_fde.client import SalesforceError

DEAL = "006000000000001AAA"
CLOSED = "006000000000002AAA"
SIGNING = "signing-secret"


class Org(SampleOrg):
    def __init__(self, refuse=None):
        super().__init__()
        self.updates = []
        self.refuse = refuse

    def update(self, table, record_id, values):
        if self.refuse:
            raise self.refuse
        self.updates.append((table, record_id, values))
        sets = ", ".join(f'"{name}" = ?' for name in values)
        self._db.execute(f'UPDATE "{table}" SET {sets} WHERE Id = ?', (*values.values(), record_id))


def propose(org, **wanted):
    return changes.propose(org, DEAL, "Agreed on the call", "user-1", **wanted)


def test_a_proposal_shows_before_and_after():
    org = Org()
    before = list(org.query(f"SELECT NextStep, Amount FROM Opportunity WHERE Id = '{DEAL}'"))[0]
    proposal = propose(org, next_step=" Send contract ", amount=before["Amount"])
    assert proposal["changes"] == [
        {"field": "NextStep", "before": before["NextStep"], "after": "Send contract"}
    ]
    assert org.updates == []


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"opportunity_id": DEAL}, "Nothing to change"),
        ({"opportunity_id": DEAL, "next_step": "x", "reason": " "}, "reason"),
        ({"opportunity_id": CLOSED, "next_step": "x"}, "is closed"),
        ({"opportunity_id": "006000000000099AAA", "next_step": "x"}, "No opportunity"),
        ({"opportunity_id": "x' OR Id != '", "next_step": "x"}, "Id"),
    ],
)
def test_bad_proposals_are_refused(arguments, message):
    with pytest.raises(ValueError, match=message):
        changes.propose(Org(), **{"reason": "ok", "requested_by": "u", **arguments})


def test_applying_twice_writes_once():
    org = Org()
    proposal = propose(org, close_date=date(2027, 2, 1), amount=5)
    assert changes.apply(org, proposal) == ("applied", "")
    assert changes.apply(org, proposal) == ("applied", "")
    assert org.updates == [("Opportunity", DEAL, {"CloseDate": "2027-02-01", "Amount": 5})]


def test_a_deal_that_moved_meanwhile_is_left_alone():
    org = Org()
    proposal = propose(org, amount=5)
    org.update("Opportunity", DEAL, {"Amount": 7})
    status, detail = changes.apply(org, proposal)
    assert (status, detail) == (
        "failed",
        "Amount changed in Salesforce after this was proposed",
    )
    assert len(org.updates) == 1


def test_a_rule_ends_it_and_an_outage_tries_again():
    proposal = propose(Org(), amount=5)
    refused = Org(SalesforceError("400: Amount needs a quote", 400))
    assert changes.apply(refused, proposal)[0] == "failed"
    with pytest.raises(SalesforceError):
        changes.apply(Org(SalesforceError("503: down", 503)), proposal)


def test_only_known_fields_can_be_written():
    proposal = propose(Org(), amount=5)
    proposal["changes"][0]["field"] = "OwnerId"
    with pytest.raises(ValueError, match="OwnerId"):
        changes.apply(Org(), proposal)


# The functions, against tables in memory.


class Slack:
    def __init__(self):
        self.posts, self.updates = [], []

    def post(self, channel, text, blocks=None):
        self.posts.append((channel, text, blocks))
        return channel, "1.2"

    def update(self, channel, ts, text):
        self.updates.append((channel, ts, text))


class Steps:
    def __init__(self):
        self.answers, self.error = [], None

    def send_task_success(self, taskToken, output):
        if self.error:
            raise ClientError({"Error": {"Code": self.error}}, "SendTaskSuccess")
        self.answers.append((taskToken, json.loads(output)))


@pytest.fixture
def world(aws, monkeypatch):
    class World:
        org, slack, steps, replies = Org(), Slack(), Steps(), []
        proposal = None

        def ask(self, token="token-1"):
            self.proposal = self.proposal or propose(self.org, amount=5)
            change_functions.approvals({"proposal": self.proposal, "task_token": token}, None)

        def report(self):
            change_functions.approvals({"proposal": self.proposal}, None)
            return self.slack.updates[-1][2]

        def click(self, status="approved", user="U0APPROVER", secret=SIGNING, age=0):
            button = {"action_id": status, "value": self.proposal["id"]}
            payload = {"type": "block_actions", "actions": [button], "user": {"id": user}}
            payload["response_url"] = "https://hooks.slack.com/actions/1"
            body = urlencode({"payload": json.dumps(payload)})
            sent = str(int(time.time()) - age)
            signed = hmac.new(secret.encode(), f"v0:{sent}:{body}".encode(), hashlib.sha256)
            headers = {
                "x-slack-request-timestamp": sent,
                "x-slack-signature": f"v0={signed.hexdigest()}",
            }
            return change_functions.decision({"headers": headers, "body": body}, None)

        def write(self):
            return change_functions.writer({"id": self.proposal["id"]}, None)["status"]

        def item(self):
            table = boto3.resource("dynamodb").Table("proposals")
            return approvals.Proposals(table).get(self.proposal["id"])

    world = World()
    settings = {"approvals_enabled": True, "approvals_channel": "C0APPROVE1"}
    operating_settings().save({**settings, "approvers": ["U0APPROVER", "U0SECOND01"]}, 0, "ana")
    monkeypatch.setenv("SLACK_TOKEN", "token")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SIGNING)
    monkeypatch.setattr(change_functions.Slack, "from_env", lambda env: world.slack)
    monkeypatch.setattr(change_functions, "_reply", lambda url, text: world.replies.append(text))
    monkeypatch.setattr(change_functions.SalesforceClient, "from_settings", lambda load: world.org)
    client = boto3.client
    monkeypatch.setattr(
        boto3, "client", lambda name: world.steps if name == "stepfunctions" else client(name)
    )
    return world


def test_from_proposal_to_salesforce(world):
    world.ask()
    channel, text, blocks = world.slack.posts[0]
    assert channel == "C0APPROVE1"
    assert "• Amount: 84,000 → 5" in text and "Why: Agreed on the call" in text
    assert [b["action_id"] for b in blocks[1]["elements"]] == ["approved", "rejected"]
    assert world.click()["statusCode"] == 200
    assert world.steps.answers == [("token-1", {"status": "approved"})]
    assert world.write() == "applied"
    assert world.org.updates == [("Opportunity", DEAL, {"Amount": 5})]
    assert "*Applied in Salesforce*\nDecided by <@U0APPROVER>" in world.report()


def test_the_writer_refuses_what_nobody_approved(world):
    world.ask()
    with pytest.raises(PermissionError):
        world.write()
    world.click("rejected")
    with pytest.raises(PermissionError):
        world.write()
    assert world.org.updates == []


def test_only_people_on_the_list_decide(world):
    world.ask()
    world.click(user="U0INTRUDER")
    assert "not on the list" in world.replies[0]
    assert world.item()["status"] == "pending"
    assert world.steps.answers == []


@pytest.mark.parametrize("forged", [{"secret": "guess"}, {"age": 600}, {"age": -600}])
def test_a_click_must_come_from_slack_just_now(world, forged):
    world.ask()
    assert world.click(**forged)["statusCode"] == 401
    assert world.item()["status"] == "pending"


def test_a_decision_is_counted_once_by_who_worked_out_the_change(world, monkeypatch, capsys):
    monkeypatch.setenv("METRICS_NAMESPACE", "test")
    world.proposal = propose(world.org, amount=5, source="call_notes.v1")
    world.ask()
    capsys.readouterr()
    world.click("rejected")
    world.click("rejected")
    first, again = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert (first["rejected"], first["prompt"]) == (1, "call_notes.v1")
    assert "rejected" not in again


def test_the_first_decision_wins(world):
    world.ask()
    world.click("rejected")
    world.click("approved", user="U0SECOND01")
    assert world.replies == ["Rejected."]
    assert world.item()["decided_by"] == "U0APPROVER"


def test_pressing_again_delivers_a_decision_that_got_stuck(world):
    world.ask()
    world.steps.error = "ThrottlingException"
    with pytest.raises(ClientError):
        world.click()
    world.steps.error = None
    world.click()
    assert world.steps.answers == [("token-1", {"status": "approved"})]


def test_a_click_after_the_wait_is_over(world):
    world.ask()
    world.steps.error = "TaskTimedOut"
    world.click()
    assert "no longer waiting" in world.replies[0]


def test_asking_again_uses_the_new_token_until_someone_decides(world):
    world.ask("old")
    world.ask("new")
    assert len(world.slack.posts) == 1
    world.click()
    assert world.steps.answers == [("new", {"status": "approved"})]
    with pytest.raises(ClientError, match="Conditional"):
        world.ask("late")


def test_a_retry_after_writing_changes_nothing(world):
    world.ask()
    world.click()
    assert [world.write(), world.write()] == ["applied", "applied"]
    assert len(world.org.updates) == 1


def test_the_archive_keeps_each_status_once_and_no_token(aws, monkeypatch):
    monkeypatch.setenv("AUDIT_BUCKET", "audit")
    bucket = boto3.client("s3")
    bucket.create_bucket(Bucket="audit")

    def image(status):
        item = {"id": "p1", "status": status, "updated_at": "2026-12-29T10:00:00.000+00:00"}
        item |= {"proposal": '{"reason": "r"}', "task_token": "secret-token"}
        return {name: {"S": value} for name, value in item.items()}

    records = [
        {"SequenceNumber": "1", "NewImage": image("pending")},
        {"SequenceNumber": "2", "NewImage": image("pending"), "OldImage": image("pending")},
        {"SequenceNumber": "3", "NewImage": image("approved"), "OldImage": image("pending")},
        {"SequenceNumber": "4", "OldImage": image("approved")},
    ]
    change_functions.archive({"Records": [{"dynamodb": record} for record in records]}, None)
    keys = [entry["Key"] for entry in bucket.list_objects_v2(Bucket="audit")["Contents"]]
    folder = "changes/date=2026-12-29/p1"
    assert keys == [f"{folder}/1-pending.json", f"{folder}/3-approved.json"]
    saved = bucket.get_object(Bucket="audit", Key=keys[1])["Body"].read().decode()
    assert json.loads(saved)["proposal"] == {"reason": "r"}
    assert "secret-token" not in saved
