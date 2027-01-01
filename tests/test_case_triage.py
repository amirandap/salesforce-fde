import boto3
import pytest

from salesforce_fde import approvals, case_triage
from salesforce_fde.case_triage import NeedsPerson, Topic
from salesforce_fde.client import SalesforceError
from salesforce_fde.deliveries import Deliveries
from salesforce_fde.jobs import Jobs
from salesforce_fde.llm import ModelError, ToolCall
from salesforce_fde.operating import InvalidSettings, Operating, parse

from .test_changes import Org, world  # noqa: F401

CASE = "500000000000005AAA"
SETTINGS = Operating(
    approvals_enabled=True,
    approvals_channel="C0APPROVE1",
    approvers=["U0APPROVER"],
    cases_enabled=True,
    cases_channel="C0SUPPORT1",
    cases_topics=["Product > Product support", "Billing > Finance", "Odd > Missing queue"],
)
TOPICS = [Topic.read(line) for line in SETTINGS.cases_topics]
ANSWER = {
    "topic": "Product",
    "priority": "High",
    "quote": "we cannot load the trucks",
    "attention": "none",
    "reply": "With more than 500 rows it is sent by email in parts.",
    "sources": ["500000000000006AAA"],
}


class Model:
    def __init__(self, error=None, **more):
        self.error, self.answer, self.asked = error, {**ANSWER, **more}, []

    def ask(self, name, prompt, text, tools):
        self.asked.append(text)
        if self.error:
            raise self.error
        return [ToolCall("sort_case", self.answer)]


class Cases(Org):
    def __init__(self):
        super().__init__()
        self.comments, self.lost = [], False

    def create(self, table, values):
        self.comments.append((table, values))
        self._db.execute(
            'INSERT INTO "CaseComment" (Id, ParentId, CommentBody, IsPublished, CreatedDate)'
            " VALUES (?, ?, ?, ?, ?)",
            (f"00a00000000009{len(self.comments)}AAA", *values.values(), "2026-12-28"),
        )
        if self.lost:
            self.lost = False
            raise SalesforceError("no answer")


def propose(org, model=None, case_id=CASE, articles="en_US"):
    return case_triage.propose(org, model or Model(), case_id, TOPICS, articles)


def test_only_what_the_customer_could_read_is_a_source():
    model = Model()
    propose(Cases(), model)
    assert "sent by email in parts" in model.asked[0]
    assert "late paying" not in model.asked[0] and "Not reviewed" not in model.asked[0]


def test_what_is_approved_is_written_once():
    org = Cases()
    proposal = propose(org)
    org.lost = True  # the comment was saved, and the answer never came
    with pytest.raises(SalesforceError):
        case_triage.save(org, proposal)
    assert case_triage.save(org, proposal) == ("applied", "")
    assert org.updates == [("Case", CASE, {"Priority": "High", "OwnerId": "00G000000000002AAA"})]
    [(table, comment)] = org.comments
    assert (table, comment["IsPublished"]) == ("CaseComment", False)
    assert "Draft of a reply, not sent:\nWith more than 500 rows" in comment["CommentBody"]


def test_a_case_that_someone_took_is_left_alone():
    org = Cases()
    proposal = propose(org)
    org.update("Case", CASE, {"OwnerId": "005000000000009AAA"})
    assert case_triage.save(org, proposal) == (
        "failed",
        "Owner changed in Salesforce after this was proposed",
    )
    org.update("Case", CASE, {"IsClosed": 1})
    assert "was closed" in case_triage.save(org, proposal)[1]
    assert org.comments == []


@pytest.mark.parametrize(
    "more",
    [
        {"sources": []},
        {"sources": ["500000000000099AAA"]},
        {"sources": ["500000000000006AAA", "x"]},
        {"reply": "It takes 3 days."},
        {"reply": " "},
    ],
)
def test_without_a_source_that_holds_it_there_is_no_draft(more):
    comment = propose(Cases(), Model(**more))["case"]["comment"]
    assert "No draft" in comment and "Draft of a reply" not in comment


@pytest.mark.parametrize(
    ("more", "why"),
    [
        ({"topic": "Other"}, "no clear topic"),
        ({"quote": "they are losing money"}, "no clear topic"),
        ({"topic": "Odd"}, "no queue called Missing queue"),
        ({"attention": "legal"}, "legal"),
        ({"priority": "Urgent"}, "could not be read"),
        ({"error": ModelError("down")}, "could not be read"),
    ],
)
def test_in_doubt_it_goes_to_a_person(more, why):
    with pytest.raises(NeedsPerson, match=why):
        propose(Cases(), Model(**more))


@pytest.mark.parametrize(
    "text", ["My lawyer will call you", "I will sue you", "Nos hackearon", "under the GDPR"]
)
def test_the_clearest_words_do_not_reach_a_model(text):
    org, model = Cases(), Model()
    org._db.execute('UPDATE "Case" SET Description = ?', (text,))
    with pytest.raises(NeedsPerson):
        propose(org, model)
    assert model.asked == []


class Slack:
    def __init__(self):
        self.posts = []

    def post(self, channel, text):
        self.posts.append((channel, text))


class Approvals:
    def __init__(self):
        self.started, self.error = [], None

    def start(self, proposal):
        if self.error:
            raise self.error
        self.started.append(proposal["id"])


@pytest.fixture
def desk(aws):
    class Desk:
        slack, workflow, model, queued, org = Slack(), Approvals(), Model(), [], Cases()

        def run(self, settings=SETTINGS, **message):
            deliveries = Deliveries(boto3.resource("dynamodb").Table("deliveries"))
            send = lambda job, group: self.queued.append((job, group))  # noqa: E731
            Jobs(
                self.org,
                self.slack,
                settings,
                send,
                deliveries,
                self.workflow,
                self.model,
                "https://x",
            ).run(message)

    desk = Desk()
    desk.queued = []
    return desk


def test_every_new_case_is_queued_once(desk):
    for minute in (0, 5, 10):
        desk.run(job="find_cases", scheduled_at=f"2026-12-28T13:{minute:02d}:00Z", every_minutes=5)
    found = [group for _, group in desk.queued]
    assert found == [f"50000000000000{n}AAA" for n in (2, 5, 7, 8, 9)]
    assert desk.queued[0][0] == {"job": "case_triage", "case_id": "500000000000002AAA"}


def test_a_case_is_sorted_once(desk):
    for _ in range(3):
        desk.run(job="case_triage", case_id=CASE)
    assert len(desk.model.asked) == len(desk.workflow.started) == 1


def test_an_error_on_the_way_is_tried_again(desk):
    desk.workflow.error = ConnectionError()
    with pytest.raises(ConnectionError):
        desk.run(job="case_triage", case_id=CASE)
    desk.workflow.error = None
    desk.run(job="case_triage", case_id=CASE)
    assert len(desk.workflow.started) == 1


def test_a_person_hears_about_a_sensitive_case_once(desk):
    for _ in range(2):
        desk.run(job="case_triage", case_id="500000000000007AAA")
    [(channel, text)] = desk.slack.posts
    assert channel == "C0SUPPORT1"
    assert "hacked" not in text and "500000000000007AAA" in text


def test_closed_or_turned_off_is_nothing_to_do(desk):
    desk.run(job="case_triage", case_id="500000000000006AAA")
    desk.run(settings=Operating(), job="case_triage", case_id=CASE)
    assert (desk.slack.posts, desk.workflow.started, desk.model.asked) == ([], [], [])


def test_from_the_case_to_salesforce(world):  # noqa: F811
    world.org = Cases()
    world.proposal = propose(world.org)
    world.ask()
    text = world.slack.posts[0][1]
    assert "• Priority: Medium → High\n• Owner: Dana Ruiz → Product support" in text
    assert "Draft of a reply, not sent" in text
    world.click()
    assert [world.write(), world.write()] == ["applied", "applied"]
    assert len(world.org.comments) == 1


def test_a_long_draft_fits_in_slack():
    proposal = propose(Cases())
    proposal["case"]["comment"] = "x" * 4000
    assert len(approvals.describe(proposal, "ana")) < 3000


@pytest.mark.parametrize(
    ("values", "field"),
    [({"cases_topics": ["Billing"]}, "Billing > Name"), ({"cases_articles": "english"}, "en_US")],
)
def test_the_settings_say_how_to_write_them(values, field):
    with pytest.raises(InvalidSettings) as error:
        parse(values)
    assert field in next(iter(error.value.fields.values()))
