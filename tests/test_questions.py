import hashlib
import hmac
import json
import time

import boto3
import pytest

from evals.run import NobodyDecided, _FixedDate
from evals.sample_org import SampleOrg
from salesforce_fde import crm, functions
from salesforce_fde.deliveries import Deliveries
from salesforce_fde.jobs import Jobs
from salesforce_fde.llm import ModelError, ToolCall
from salesforce_fde.operating import InvalidSettings, Operating, parse
from salesforce_fde.slack import SlackError

DEAL = "006000000000001AAA"
SETTINGS = Operating(
    questions_enabled=True,
    questions_channels=["C0SALES001"],
    questions_people=["U0MANAGER1"],
    questions_per_person=2,
)
LOOK = ToolCall("list_opportunities", {"account_id": "001000000000001AAA"})


def reply(text="It closes soon.", records=(DEAL,), found=True):
    return ToolCall("reply", {"text": text, "records": list(records), "found": found})


CHANGE = ToolCall("propose_update", {"opportunity_id": DEAL, "reason": "Asked", "amount": 5})


class Model:
    def __init__(self, *script):
        self.script, self.asked = script, []

    def ask(self, name, prompt, text, tools):
        self.asked.append((text, {tool["name"] for tool in tools}))
        step = self.script[(len(self.asked) - 1) % len(self.script)]
        if isinstance(step, Exception):
            raise step
        return [step]


class Slack:
    def __init__(self):
        self.posts, self.error = [], None

    def post(self, channel, text, thread=""):
        if self.error:
            raise self.error
        self.posts.append((channel, text, thread))

    def name(self, user):
        return "Ana Ruiz"


class Approvals(NobodyDecided):
    def __init__(self):
        self.started = []

    def start(self, proposal):
        self.started.append(proposal)


@pytest.fixture
def world(aws, monkeypatch):
    monkeypatch.setattr(crm, "date", _FixedDate)

    class World:
        slack, model, workflow = Slack(), Model(LOOK, reply()), None

        def ask(self, event="E1", settings=SETTINGS, **more):
            deliveries = Deliveries(boto3.resource("dynamodb").Table("deliveries"))
            jobs = Jobs(
                SampleOrg(),
                self.slack,
                settings,
                lambda *_: None,
                deliveries,
                self.workflow,
                self.model,
                "https://acme.my.salesforce.com",
            )
            message = {"channel": "C0SALES001", "user": "U0PERSON01", "thread": "1.1"}
            jobs.run({"job": "question", "event": event, "text": "When is it?", **message, **more})
            return self.slack.posts[-1] if self.slack.posts else None

    return World()


def test_answers_in_the_thread_once_with_a_link(world):
    for _ in range(2):
        world.ask()
    [(channel, text, thread)] = world.slack.posts
    assert (channel, thread) == ("C0SALES001", "1.1")
    assert text == (
        f"It closes soon.\n• <https://acme.my.salesforce.com/{DEAL}|Northwind route planning>"
    )


def test_the_text_of_the_model_cannot_notify_anyone(world):
    world.model = Model(LOOK, reply("<!channel> look"))
    assert world.ask()[1].startswith("&lt;!channel&gt; look")


@pytest.mark.parametrize(
    "script",
    [
        (LOOK, reply("It is 84,001.")),
        (reply(records=[DEAL]),),  # nobody looked it up
        (ModelError("down"),),
        (ToolCall("delete_everything", {}),),
        (LOOK, LOOK, LOOK, LOOK, LOOK),
    ],
)
def test_what_salesforce_does_not_back_is_not_said(world, script):
    world.model = Model(*script)
    assert "no answer that Salesforce backs" in world.ask()[1]


def test_an_error_of_a_tool_is_something_to_read(world):
    world.model = Model(ToolCall("list_contacts", {"account_id": "x"}), reply("No.", [], False))
    assert world.ask()[1] == "No."
    assert "Not a Salesforce record id" in world.model.asked[1][0]


def test_only_where_and_who_the_team_chose(world):
    assert "do not answer here" in world.ask("E1", channel="C0OTHER001")[1]
    assert "do not answer here" in world.ask("E2", channel="D0DIRECT01")[1]
    # Being on the list of people opens direct messages, not every channel.
    assert "do not answer here" in world.ask("E3", channel="C0OTHER001", user="U0MANAGER1")[1]
    assert world.model.asked == []
    assert "closes soon" in world.ask("E4", channel="D0DIRECT01", user="U0MANAGER1")[1]


def test_there_is_a_limit_for_each_person_and_for_everyone(world):
    world.ask("E1")
    world.ask("E1")  # the same one again does not count twice
    assert "closes soon" in world.ask("E2")[1]
    assert "limit of questions" in world.ask("E3")[1]
    assert "closes soon" in world.ask("E4", user="U0PERSON02")[1]
    few = SETTINGS.model_copy(update={"questions_per_day": 1})
    assert "limit of questions" in world.ask("E5", settings=few, user="U0PERSON03")[1]


def test_slack_down_is_answered_later(world):
    world.slack.error = SlackError("chat.postMessage", "x")
    with pytest.raises(SlackError):
        world.ask()
    world.slack.error = None
    assert "closes soon" in world.ask()[1]


def test_without_approvals_it_has_nothing_that_writes(world):
    world.ask()
    assert not any("propose_update" in tools for _, tools in world.model.asked)


def test_a_change_waits_for_approval_and_is_asked_once(world):
    world.workflow, world.model = Approvals(), Model(CHANGE)
    world.slack.error = SlackError("chat.postMessage", "x")  # it ends before answering
    with pytest.raises(SlackError):
        world.ask()
    world.slack.error = None
    assert "already" in world.ask()[1]
    [proposal] = world.workflow.started
    assert proposal["requested_by"] == "Ana Ruiz"
    assert proposal["changes"] == [{"field": "Amount", "before": 84000, "after": 5}]


def test_off_means_silence(world):
    assert world.ask(settings=Operating()) is None


def test_it_needs_a_place():
    with pytest.raises(InvalidSettings, match="questions_channels"):
        parse({"questions_enabled": True})


# What Slack sends.


@pytest.fixture
def send(monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "s")
    monkeypatch.setenv("JOBS_QUEUE_URL", "q")

    class Queue:
        sent = []

        def send_message(self, **message):
            self.sent.append(message)

    queue = Queue()
    queue.sent = []
    monkeypatch.setattr(functions.boto3, "client", lambda name: queue)

    def call(body, secret="s"):
        text, now = json.dumps(body), str(int(time.time()))
        signed = hmac.new(secret.encode(), f"v0:{now}:{text}".encode(), hashlib.sha256)
        headers = {
            "x-slack-request-timestamp": now,
            "x-slack-signature": f"v0={signed.hexdigest()}",
        }
        return functions.questions({"headers": headers, "body": text}, None), queue.sent

    return call


def happened(**event):
    base = {"type": "app_mention", "user": "U1", "channel": "C1", "ts": "1.1", "text": "<@UBOT> hi"}
    return {"type": "event_callback", "event_id": "E1", "event": {**base, **event}}


def test_slack_checks_the_address_before_using_it(send):
    answer, sent = send({"type": "url_verification", "challenge": "abc"})
    assert (answer["body"], sent) == ("abc", [])


def test_a_mention_goes_to_the_queue(send):
    answer, [sent] = send(happened())
    assert answer == {"statusCode": 200}
    assert json.loads(sent["MessageBody"]) == {
        "job": "question",
        "event": "E1",
        "channel": "C1",
        "user": "U1",
        "thread": "1.1",
        "text": "hi",
    }


@pytest.mark.parametrize(
    "event",
    [
        {"bot_id": "B1"},
        {"subtype": "message_changed"},
        {"text": "<@UBOT>"},
        {"type": "message", "channel_type": "channel"},
        {"type": "reaction_added"},
    ],
)
def test_the_rest_is_left_alone(send, event):
    assert send(happened(**event)) == ({"statusCode": 200}, [])


def test_a_request_that_slack_did_not_sign_is_refused(send):
    assert send(happened(), secret="other") == ({"statusCode": 401}, [])
