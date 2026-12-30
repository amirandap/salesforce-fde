import pytest

from evals.run import _FixedDate
from evals.sample_org import SampleOrg
from salesforce_fde import call_notes, prompts
from salesforce_fde.llm import ModelError, ToolCall

DEAL = "006000000000001AAA"
NOTES = """Legal is fine with the redlines.
We agreed on 90k and I send the  “final” contract on Wednesday.
They sign on January 22."""


class Model:
    def __init__(self, *found, calls=None):
        self.calls = calls or [ToolCall("record_changes", {"changes": list(found)})]

    def ask(self, name, prompt, text, tools):
        self.text, self.prompt = text, prompt
        return self.calls


def found(field, value, quote):
    return {"field": field, "value": value, "quote": quote}


AMOUNT = found("Amount", "90000", "We agreed on 90k")


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(call_notes, "date", _FixedDate)


def read(*changes, notes=NOTES, **options):
    return call_notes.propose(SampleOrg(), Model(*changes, **options), DEAL, notes, "user-1")


def test_a_reading_becomes_a_proposal_with_its_evidence():
    reading = read(
        AMOUNT,
        found("NextStep", "Send the final contract", 'i send the "final" contract'),
        found("CloseDate", "2027-01-22", "They sign on January 22"),
    )
    proposal = reading["proposal"]
    assert {c["field"]: c["after"] for c in proposal["changes"]} == {
        "Amount": 90000,
        "NextStep": "Send the final contract",
        "CloseDate": "2027-01-22",
    }
    assert "Amount: “We agreed on 90k”" in proposal["reason"]
    assert (proposal["source"], proposal["requested_by"]) == ("call_notes.v1", "user-1")
    assert reading["left_out"] == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (found("NextStep", "Give a discount", "They asked for 20% off"), "not in the notes"),
        (found("Amount", "95000", "We agreed on 90k"), "does not say that number"),
        (found("Amount", "a lot", "We agreed on 90k"), "not an amount"),
        (found("StageName", "Closed Won", "They sign on January 22"), "not an open stage"),
        (found("StageName", "Verbal Commit", "We agreed on 90k"), "not an open stage"),
        (found("CloseDate", "2026-01-22", "They sign on January 22"), "already passed"),
        (found("CloseDate", "January 22", "They sign on January 22"), "not a date"),
    ],
)
def test_what_does_not_hold_up_is_left_out_and_reported(change, reason):
    good = AMOUNT if change["field"] != "Amount" else found("CloseDate", "2027-01-22", "January 22")
    reading = read(good, change)
    assert [c["field"] for c in reading["proposal"]["changes"]] == [good["field"]]
    assert reason in reading["left_out"][0]
    with pytest.raises(ValueError, match=f"change nothing.*{reason}"):
        read(change)


def test_two_values_for_a_field_keep_the_first():
    reading = read(AMOUNT, found("Amount", "22", "January 22"))
    assert reading["proposal"]["changes"][0]["after"] == 90000
    assert reading["left_out"] == ["Amount: the notes give more than one value"]


def test_a_value_salesforce_already_has_is_no_change():
    with pytest.raises(ValueError, match="change nothing"):
        read(found("Amount", "84000", "stays at 84,000"), notes="The price stays at 84,000.")


@pytest.mark.parametrize(
    "calls",
    [
        [ToolCall("something_else", {"changes": []})],
        [ToolCall("record_changes", {"changes": [found("OwnerId", "x", "redlines")]})],
        [ToolCall("record_changes", {})],
        [ToolCall("record_changes", {"changes": []})] * 2,
    ],
)
def test_an_answer_in_another_form_is_an_error_without_the_notes(calls):
    with pytest.raises(ModelError) as error:
        read(calls=calls)
    assert "redlines" not in str(error.value)


def test_an_answer_with_no_call_is_an_error():
    model = Model()
    model.calls = []
    with pytest.raises(ModelError):
        call_notes.propose(SampleOrg(), model, DEAL, NOTES, "u")


def test_the_model_sees_the_deal_and_only_stages_it_may_use():
    model = Model(AMOUNT)
    call_notes.propose(SampleOrg(), model, DEAL, NOTES, "u")
    assert "Day of the call: Monday, 2026-12-28" in model.text
    assert "Amount: 84000" in model.text and NOTES in model.text
    assert "Negotiation/Review" in model.text
    assert "Closed Won" not in model.text and "Verbal Commit" not in model.text


@pytest.mark.parametrize(
    ("text", "amounts"),
    [
        ("$110,000.50", {110000.5}),
        ("1.2 million or 1.1M", {1200000, 1100000}),
        ("40 thousand", {40000}),
        ("30 meetings", {30}),
    ],
)
def test_reads_amounts_as_people_write_them(text, amounts):
    assert call_notes._amounts(text) == amounts


def test_the_newest_version_of_a_prompt_is_used(monkeypatch):
    saved = [(f"call_notes.v{n}", f"text {n}") for n in (1, 10, 9)]
    monkeypatch.setattr(prompts, "_versions", lambda name: saved)
    assert prompts.load("call_notes") == prompts.Prompt("call_notes.v10", "text 10")


def test_unknown_prompts_fail():
    with pytest.raises(LookupError):
        prompts.load("nothing")
