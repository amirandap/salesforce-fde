import json
from pathlib import Path

import boto3
import pytest
from pydantic import ValidationError

from evals.run import _FixedDate
from evals.sample_org import SampleOrg
from salesforce_fde import call_notes, crm, customer_email
from salesforce_fde.customer_email import Mail, NeedsPerson, newest, propose
from salesforce_fde.deliveries import Deliveries
from salesforce_fde.engine import StepFunctions
from salesforce_fde.jobs import Jobs
from salesforce_fde.llm import ModelError, ToolCall
from salesforce_fde.operating import Operating
from salesforce_fde.slack import SlackError

ID = "6f1c0d2ab94e7f5c83d10a7be2f4c6590d3e8a71"
SETTINGS = Operating(
    approvals_enabled=True,
    approvals_channel="C0APPROVE1",
    approvers=["U0APPROVER"],
    emails_enabled=True,
    emails_channel="C0EMAILS01",
)


def mail(**more):
    return {
        "version": 1,
        "id": ID,
        "route": "call_to_crm",
        "reason": None,
        "from": "contact1@example.com",
        "verified": True,
        "subject": "Our <deal>",
        "text": "We accept the price of 90,000.",
        "text_cut": False,
        "attachments": [],
        **more,
    }


class Model:
    def __init__(self, error=None):
        self.error, self.asked = error, []

    def ask(self, name, prompt, text, tools):
        self.asked.append((name, text))
        if self.error:
            raise self.error
        found = {"field": "Amount", "value": "90000", "quote": "We accept the price of 90,000"}
        return [ToolCall("record_changes", {"changes": [found]})]


class Slack:
    def __init__(self):
        self.posts, self.error = [], None

    def post(self, channel, text):
        if self.error:
            raise self.error
        self.posts.append((channel, text))


class Steps:
    """Step Functions, that does not start one name twice."""

    class exceptions:
        class ExecutionAlreadyExists(Exception):
            pass

    def __init__(self):
        self.started = {}

    def start_execution(self, stateMachineArn, name, input):
        if name in self.started:
            raise self.exceptions.ExecutionAlreadyExists
        self.started[name] = json.loads(input)


@pytest.fixture(autouse=True)
def today(monkeypatch):
    for module in (call_notes, crm):
        monkeypatch.setattr(module, "date", _FixedDate)


@pytest.fixture
def world(aws):
    class World:
        slack, steps, model = Slack(), Steps(), Model()

        def run(self, settings=SETTINGS, **more):
            deliveries = Deliveries(boto3.resource("dynamodb").Table("deliveries"))
            workflow = StepFunctions("arn", self.steps)
            jobs = Jobs(
                SampleOrg(), self.slack, settings, lambda *_: None, deliveries, workflow, self.model
            )
            jobs.run({"job": "customer_email", "mail": mail(**more)})

    return World()


def test_an_email_waits_for_approval_once(world):
    for _ in range(3):
        world.run(attachments=[{"name": "po.pdf", "type": "application/pdf", "bytes": 10}])
    [(name, started)] = world.steps.started.items()
    proposal = started["proposal"]
    assert name == proposal["id"] == ID[:32]
    assert proposal["changes"] == [{"field": "Amount", "before": 84000, "after": 90000}]
    assert proposal["requested_by"] == "contact1@example.com"
    assert proposal["source"] == "customer_email.v1"
    assert proposal["reason"] == (
        "From an email. Amount: “We accept the price of 90,000” Not read: po.pdf."
    )
    assert world.slack.posts == []


@pytest.mark.parametrize(
    ("more", "why"),
    [
        ({"route": "person", "reason": "x.example is not on the list"}, "x.example is not on"),
        ({"verified": False}, "could not be verified"),
        ({"from": "nobody@example.com"}, "No account has a contact"),
        ({"text_cut": True}, "too long"),
        ({"text": "Thanks"}, "the quote is not in the email"),
    ],
)
def test_in_doubt_a_person_hears_about_it_once(world, more, why):
    for _ in range(2):
        world.run(**more)
    [(channel, text)] = world.slack.posts
    assert channel == "C0EMAILS01"
    assert "Our &lt;deal&gt;" in text and why in text
    assert world.steps.started == {}


def test_what_is_not_verified_never_reaches_the_model(world):
    world.run(verified=False)
    world.run(route="person")
    assert world.model.asked == []


def test_slack_down_is_tried_again(world):
    world.slack.error = SlackError("chat.postMessage", "x")
    with pytest.raises(SlackError):
        world.run(verified=False)
    world.slack.error = None
    world.run(verified=False)
    assert len(world.slack.posts) == 1


def test_a_model_that_does_not_answer_well_leaves_it_to_a_person(world):
    world.model.error = ModelError("no")
    world.run()
    assert "could not be read" in world.slack.posts[0][1]


def test_nothing_happens_while_it_is_off(world):
    world.run(settings=Operating())
    assert (world.slack.posts, world.steps.started, world.model.asked) == ([], {}, [])


def test_two_accounts_or_two_deals_are_not_guessed(monkeypatch):
    org, message = SampleOrg(), Mail.model_validate(mail())
    deal = {"Id": "006000000000001AAA", "Name": "One"}
    with monkeypatch.context() as patched, pytest.raises(NeedsPerson, match="2 open deals: One"):
        patched.setattr(crm, "list_opportunities", lambda *_, **__: [deal, deal])
        propose(org, Model(), message)
    with monkeypatch.context() as patched, pytest.raises(NeedsPerson, match="no open deal"):
        patched.setattr(crm, "list_opportunities", lambda *_, **__: [])
        propose(org, Model(), message)
    people = [{"AccountId": "a", "Account": "A"}, {"AccountId": "b", "Account": "B"}]
    monkeypatch.setattr(crm, "find_contacts", lambda *_: people)
    with pytest.raises(NeedsPerson, match="2 accounts have"):
        propose(org, Model(), message)


@pytest.mark.parametrize(
    "older",
    [
        "On Mon, Dec 21, 2026 at 9:14 AM Dana Ruiz\n<dana@example.com> wrote:\n> price is 1",
        "El lun, 21 dic 2026 a las 9:14, Dana (<dana@example.com>) escribió:\n> price is 1",
        "-----Original Message-----\nFrom: Dana\nprice is 1",
        "From: Dana Ruiz <dana@example.com>\nSent: Monday\nTo: Elena\nSubject: x\n\nprice is 1",
        "De: Dana Ruiz\r\nEnviado el: lunes\r\nPara: Elena\r\nAsunto: x\r\n\r\nprice is 1",
        "________________________________\nFrom: Dana\nprice is 1",
        "> price is 1",
    ],
)
def test_reads_only_what_is_new(older):
    assert newest(f"We agree.\n\nFrom now on write to Ana.\n\n{older}") == (
        "We agree.\n\nFrom now on write to Ana."
    )


def test_reads_the_message_of_the_intake():
    example = json.loads((Path(__file__).parent / "mail_message.json").read_text())
    message = Mail.model_validate(example)
    assert (message.sender, message.attachments[0].name) == ("ana@shop.example", "pump.jpg")
    with pytest.raises(ValidationError):
        Mail.model_validate({**example, "id": "../x"})
    assert customer_email.PERSON == "person"
