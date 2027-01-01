import pytest

from evals.run import _FixedDate
from salesforce_fde import approvals, crm, deal_desk
from salesforce_fde.client import SalesforceError
from salesforce_fde.llm import ModelError, ToolCall
from salesforce_fde.operating import InvalidSettings, Operating, parse

from .test_changes import DEAL, Org, world  # noqa: F401


class Model:
    def __init__(self, opening="Northwind Freight, 84,000 with 16% off.", questions=()):
        self.answer = [
            ToolCall("write_opening", {"opening": opening, "questions": list(questions)})
        ]

    def ask(self, *_):
        return self.answer


class NotesOrg(Org):
    def __init__(self):
        super().__init__()
        self.notes, self.fail_after = [], False

    def create(self, table, values):
        self.notes.append((table, values))
        self._db.execute(
            'INSERT INTO "Note" VALUES (?, ?, ?, ?)',
            (f"00200000000009{len(self.notes)}AAA", *values.values()),
        )
        if self.fail_after:
            self.fail_after = False
            raise SalesforceError("no answer")


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(crm, "date", _FixedDate)


def draft(org, model=None):
    return deal_desk.draft(org, model or Model(), DEAL, "ana")


def test_every_figure_comes_with_its_field():
    proposal = draft(NotesOrg())
    assert (proposal["amount"], proposal["discount"]) == (84000, 16)
    body = proposal["note"]["body"]
    assert body.startswith("Northwind Freight, 84,000 with 16% off.\n\nFacts\n")
    facts = body.split("Facts\n")[1].split("\n\n")[0].splitlines()
    assert all(line.endswith(")") for line in facts[2:])


@pytest.mark.parametrize(
    ("opening", "figure"),
    [
        ("They pay 85,000.", "85,000"),
        ("They pay 84k, 17% off.", "17"),
        ("Signing saves ninety days.", "ninety"),
    ],
)
def test_a_figure_that_is_not_in_salesforce_stops_the_note(opening, figure):
    with pytest.raises(ValueError, match=f"not in Salesforce: {figure}"):
        draft(NotesOrg(), Model(opening))
    with pytest.raises(ValueError, match=figure):
        draft(NotesOrg(), Model(questions=[opening]))


def test_an_answer_out_of_form_is_not_a_note():
    model = Model()
    model.answer = []
    with pytest.raises(ModelError):
        draft(NotesOrg(), model)


def test_saving_twice_leaves_one_note():
    org = NotesOrg()
    proposal = draft(org)
    org.fail_after = True  # it was saved, and the answer never came
    with pytest.raises(SalesforceError):
        deal_desk.save(org, proposal)
    assert deal_desk.save(org, proposal) == ("applied", "")
    [(table, note)] = org.notes
    assert (table, note["ParentId"], note["Body"]) == ("Note", DEAL, proposal["note"]["body"])


@pytest.mark.parametrize(
    "change",
    [
        f"UPDATE Opportunity SET Amount = 80000 WHERE Id = '{DEAL}'",
        "UPDATE OpportunityLineItem SET UnitPrice = 1, TotalPrice = 1",
        "DELETE FROM OpportunityContactRole",
        f"UPDATE Opportunity SET IsClosed = 1 WHERE Id = '{DEAL}'",
    ],
)
def test_a_deal_that_changed_is_not_described_anymore(change):
    org = NotesOrg()
    proposal = draft(org)
    org._db.execute(change)
    assert deal_desk.save(org, proposal)[0] == "failed"
    assert org.notes == []


def test_a_call_with_the_customer_does_not_change_the_deal():
    org = NotesOrg()
    proposal = draft(org)
    org._db.execute("UPDATE Opportunity SET LastActivityDate = '2026-12-28'")
    assert deal_desk.save(org, proposal) == ("applied", "")


def test_a_refusal_ends_it():
    org = NotesOrg()
    proposal = draft(org)
    org.create = lambda *_: (_ for _ in ()).throw(SalesforceError("403: no", 403))
    assert deal_desk.save(org, proposal) == ("failed", "Salesforce refused: 403: no")


def test_from_the_draft_to_salesforce(world, monkeypatch):  # noqa: F811
    world.org = NotesOrg()
    world.proposal = draft(world.org)
    world.ask()
    text = world.slack.posts[0][1]
    assert text.startswith("*Note for Northwind route planning, Northwind Freight*")
    world.click()
    assert [world.write(), world.write()] == ["applied", "applied"]
    assert len(world.org.notes) == 1


def test_a_big_discount_needs_someone_else(world, monkeypatch):  # noqa: F811
    chosen = Operating(
        approvals_enabled=True,
        approvals_channel="C0APPROVE1",
        approvers=["U0APPROVER"],
        senior_discount=15,
        senior_approvers=["U0DIRECTOR"],
    )

    class Saved:
        def current(self):
            return chosen

    monkeypatch.setattr("salesforce_fde.change_functions.operating_settings", Saved)
    world.org = NotesOrg()
    world.proposal = draft(world.org)
    world.ask()
    world.click()
    assert "list for big deals" in world.replies[0]
    assert world.item()["status"] == "pending"
    world.click(user="U0DIRECTOR")
    assert world.item()["decided_by"] == "U0DIRECTOR"


@pytest.mark.parametrize(
    ("amount", "discount", "senior"),
    [(99999, 14.9, False), (100000, None, True), (None, 15, True), (None, None, False)],
)
def test_who_can_approve(amount, discount, senior):
    limits = {"senior_amount": 100000, "senior_discount": 15, "senior_approvers": ["U0DIRECTOR"]}
    chosen = parse({"approvers": ["U0APPROVER"], **limits})
    allowed = chosen.can_approve({"amount": amount, "discount": discount})
    assert ("U0APPROVER" in allowed) is not senior
    assert "U0DIRECTOR" in allowed


def test_a_limit_needs_people():
    with pytest.raises(InvalidSettings, match="senior_approvers"):
        parse({"senior_amount": 5})


def test_a_long_note_is_cut_only_in_slack():
    proposal = draft(NotesOrg())
    proposal["note"]["body"] = "x" * 9000
    text = approvals.describe(proposal, "ana")
    assert len(text) < 3000 and "saved whole" in text
