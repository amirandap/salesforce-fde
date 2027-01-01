import io
import json
from datetime import UTC, date, datetime

import boto3
import httpx
import pytest

from evals.sample_org import SampleOrg
from salesforce_fde import change_functions, crm, functions, phone
from salesforce_fde.client import SalesforceError
from salesforce_fde.deliveries import Deliveries
from salesforce_fde.jobs import Jobs
from salesforce_fde.llm import ModelError, ToolCall
from salesforce_fde.operating import InvalidSettings, Operating, SettingsTable, parse
from salesforce_fde.phone import Call, Calls, Line, Record, Rules, free_times, notice

NOW = datetime(2026, 12, 28, 15, tzinfo=UTC)  # Monday, 10:00 in New York
SETTINGS = Operating(phone_enabled=True, phone_channel="C0PHONE123", phone_company="Acme")
EVENT = Record(
    table="Event",
    subject="New routes",
    start="2026-12-29T11:00:00-05:00",
    end="2026-12-29T11:30:00-05:00",
)
CASE = Record(table="Case", subject="It does not open", description="Since yesterday")


class Model:
    """Answers the steps it was given, one for each turn."""

    def __init__(self, *steps):
        self.steps, self.read = list(steps), []

    def ask(self, name, prompt, text, tools):
        self.read.append(text)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return [ToolCall(*step)]


class World:
    def __init__(self, *steps, rules=Rules(), now=NOW):  # noqa: B008
        self.org, self.model, self.rules = SampleOrg(), Model(*steps), rules
        self.calls = Calls(boto3.resource("dynamodb").Table("calls"))
        self.call = Call(id="call-1", number="+15550100001", started=NOW.isoformat())
        self.now, self.writer = now, self.org

    def write(self, call_id):
        return phone.write(self.writer, self.calls.get(call_id), self.rules)

    def say(self, text="..."):
        line = Line(self.org, self.model, self.calls, self.rules, self.write, self.now)
        return line.turn(self.call, text)

    def made(self, table):
        query = f"SELECT Subject, Description FROM {table} WHERE Description LIKE '%Phone call%'"
        return list(self.org.query(query))


@pytest.fixture
def world(aws):
    def start(*steps, **more):
        known = more.pop("known", True)
        made = World(*steps, **more)
        if known:
            [who] = crm.find_contacts_by_phone(made.org, made.call.number)
            made.call.known = phone.Known(
                id=who["Id"],
                name=who["Name"],
                account_id=who["AccountId"],
                account=who["Account"],
                owner_id=who["OwnerId"],
                owner=who["Owner"],
            )
        return made

    return start


def test_a_whole_call(world):
    one = world(
        ("book", {"topic": "New routes", "day": "2026-12-29", "at": "11:00"}),
        ("identify", {"name": "Elena Voss", "number": ""}),
        ("identify", {"name": "", "number": "AC-1041"}),
        ("answer", {"yes": True}),
        ("answer", {"yes": False}),
        known=False,
    )
    assert "your full name and your account number" in one.say("A meeting tomorrow at 11")
    assert one.say("Elena Voss").startswith("To look at your account I need your account number")
    said = one.say("A C 1041")
    assert said == (
        "Thank you, Elena Voss. A meeting on Tuesday, December 29 at 11 AM. Is that right?"
    )
    assert one.made("Event") == []
    assert one.say("Yes").startswith("Done. You have a meeting with Dana Ruiz")
    assert [row["Subject"] for row in one.made("Event")] == ["New routes"]
    assert one.say("No, thanks") == "Thank you for calling. Goodbye."
    saved = one.calls.get("call-1")
    assert saved.ended == "goodbye" and len(saved.turns) == 10
    assert saved.summary().startswith("Elena Voss, Northwind Freight. Booked Tuesday")


def test_the_model_never_reads_the_account(world):
    one = world(("look_up", {"what": "deal"}), known=False)
    one.say("How is our order?")
    assert "The caller proved who they are: no" in one.model.read[0]
    assert "Northwind" not in one.model.read[0] and "Elena" not in one.model.read[0]
    assert one.org.queries == []


@pytest.mark.parametrize(
    "number", ["+15550100001", "555.010.0001", "(555) 010-0001", "+1 555 010 0001 ext 4"]
)
def test_finds_the_number_however_it_was_typed(number):
    org = SampleOrg()
    org._db.execute("UPDATE Contact SET Phone = ? WHERE Name = 'Elena Voss'", [number])
    assert [c["Name"] for c in crm.find_contacts_by_phone(org, "+15550100001")] == ["Elena Voss"]
    assert crm.find_contacts_by_phone(org, "") == []
    assert crm.find_contacts_by_phone(org, "0001") == []


def test_wrong_answers_add_up_through_the_day(world):
    wrong = ("identify", {"name": "Elena Voss", "number": "AC9999"})
    for _ in range(3):
        one = world(wrong, wrong, wrong, known=False)
        one.say(), one.say()
        assert "put you through" in one.say()
    right = ("identify", {"name": "Elena Voss", "number": "AC1041"})
    one = world(right, known=False)
    one.say()
    assert one.call.known is None
    tomorrow = world(right, known=False, now=datetime(2026, 12, 29, 15, tzinfo=UTC))
    tomorrow.say()
    assert tomorrow.call.known.name == "Elena Voss"


def test_a_late_yes_opens_nothing(world):
    one = world(("look_up", {"what": "cases"}), ("answer", {"yes": True}))
    one.call.pending = CASE
    one.say("Wait, do I have open cases?")
    assert one.say("Yes") == "What do you need?"
    assert one.made("Case") == []


def test_writes_once_even_if_it_is_asked_twice(world):
    one = world()
    one.call.confirmed, one.call.writing = CASE, True
    one.calls.save(one.call)
    first = one.write("call-1")
    assert first.startswith("saved 0000") and one.write("call-1") == first
    assert len(one.made("Case")) == 1


def test_nothing_is_written_without_a_yes(world):
    one = world()
    one.call.pending = CASE
    one.calls.save(one.call)
    with pytest.raises(PermissionError):
        one.write("call-1")


class Broken(SampleOrg):
    def __init__(self, error, saves=False):
        super().__init__()
        self.error, self.saves = error, saves

    def create(self, table, values):
        if self.saves:
            super().create(table, values)
        raise self.error


@pytest.mark.parametrize(
    ("error", "saves", "result"),
    [
        (httpx.ReadTimeout("slow"), True, "saved"),
        (httpx.ReadTimeout("slow"), False, "unknown"),
        (SalesforceError("busy", 503), True, "saved"),
        (SalesforceError("not allowed", 403), False, "refused"),
    ],
)
def test_done_is_what_salesforce_has_and_not_what_it_answered(world, error, saves, result):
    one = world(("answer", {"yes": True}))
    one.writer, one.call.pending = Broken(error, saves), CASE
    said = one.say("Yes")
    assert said.startswith("Done." if result == "saved" else "I could not open the case")
    assert bool(one.call.messages) == (result != "saved")


def test_a_time_taken_meanwhile_is_not_booked_twice(world):
    one = world(("answer", {"yes": True}))
    one.call.pending = EVENT
    one.org.create(
        "Event",
        {
            "OwnerId": one.call.known.owner_id,
            "StartDateTime": "2026-12-29T16:00:00.000+0000",
            "EndDateTime": "2026-12-29T17:00:00.000+0000",
            "ShowAs": "Busy",
        },
    )
    assert "Someone just took that time" in one.say("Yes")
    assert one.made("Event") == []


def test_a_turn_that_stopped_halfway_is_not_called_done(world):
    one = world()
    one.call.confirmed, one.call.writing = CASE, True
    assert "I could not confirm the last thing" in one.say("Hello?")
    assert "I wrote it down" in one.say("Call me at 555 010 0001, it is about the app")
    assert one.call.messages == ["Call me at 555 010 0001, it is about the app"]


def test_the_message_is_taken_without_the_model(world):
    down = ModelError("Bedrock: ThrottlingException")
    one = world(down, down, down, now=datetime(2026, 12, 28, 2, tzinfo=UTC))
    one.say("I need help"), one.say("Hello?")
    assert "nobody here right now" in one.say("Hello??")
    assert "someone will call you back" in one.say("Elena, the invoice is wrong")
    assert one.call.messages == ["Elena, the invoice is wrong"]


def test_silence_ends_in_a_person(world):
    one = world()
    assert "did not hear" in one.say("")
    one.say("")
    one.say("")
    assert one.call.ended == "person"


@pytest.mark.parametrize(
    "question",
    ["Your meeting is at 5, right?", "I have cancelled it, anything else?", "See www.evil.example"],
)
def test_the_model_cannot_promise(world, question):
    assert world(("ask_again", {"question": question})).say() == phone.SORRY


def test_an_answer_in_another_form_is_not_used(world):
    one = world(("open_case", {"subject": ""}), ("refund", {}))
    assert one.say() == one.say() == "Sorry, could you say that again?"


@pytest.mark.parametrize(
    ("day", "at", "says"),
    [
        ("", "", "Which day"),
        ("2026-12-30", "", "is free at 9 AM, 9:30 AM, 10 AM"),
        ("2027-01-02", "10:00", "from Monday to Friday"),
        ("2026-12-21", "10:00", "from Monday to Friday"),
        ("2027-12-21", "10:00", "from Monday to Friday"),
        ("tomorrow", "10:00", "which day and what time"),
        ("2026-12-28", "10:00", "is free at 11 AM, 11:30 AM, 12 PM"),
        ("2026-12-29", "20:00", "is free at 3:30 PM, 4 PM, 4:30 PM"),
    ],
)
def test_only_offers_what_is_free(world, day, at, says):
    one = world(("book", {"topic": "", "day": day, "at": at}))
    assert says in one.say()
    assert one.call.pending is None


def test_a_whole_day_away_leaves_no_time():
    away = {
        "StartDateTime": "2026-12-29T00:00:00.000+0000",
        "EndDateTime": "2026-12-29T00:00:00.000+0000",
        "IsAllDayEvent": True,
    }
    assert free_times(date(2026, 12, 29), [away], Rules(), NOW) == []
    assert len(free_times(date(2026, 12, 30), [away], Rules(), NOW)) == 16


def test_each_state_hears_its_own_notice():
    lines = ["213, 310 = Words for California.", "206 = Words for Washington."]
    assert notice("General.", lines, False, "+13105550199") == "Words for California."
    assert notice("General.", lines, True, "+12125550199") == "General. This call is recorded."
    assert notice("General.", lines, False, "") == "General."
    assert notice("General.", lines, False, "+442131234567") == "General."


# The functions


@pytest.fixture
def lambdas(aws, monkeypatch):
    table = SettingsTable(boto3.resource("dynamodb").Table("settings"))
    table.save(SETTINGS.model_dump(), 0, "ana@example.com")
    org, model = SampleOrg(), Model()
    org.created = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000+0000")
    monkeypatch.setenv("PHONE_WRITER", "phone-writer")
    monkeypatch.setattr(functions, "connect", lambda seconds: org)
    monkeypatch.setattr(functions.Bedrock, "from_env", lambda env, seconds: model)
    monkeypatch.setattr(
        change_functions.SalesforceClient, "from_settings", lambda load, seconds: org
    )
    return model


def start(number="+13105550199", contact="call-9"):
    about = {"ContactId": contact, "CustomerEndpoint": number and {"Address": number}}
    event = {"Details": {"ContactData": about, "Parameters": {}}, "Name": "ContactFlowEvent"}
    return functions.answer_phone(event, None)


def turn(text, contact="call-9"):
    state = {"intent": {"name": "Any", "state": "ReadyForFulfillment"}}
    state["sessionAttributes"] = {"contact_id": contact}
    return functions.answer_phone({"inputTranscript": text, "sessionState": state}, None)


def test_connect_starts_and_lex_goes_on(lambdas):
    first = start()
    assert first["answer"] == "yes" and "automated assistant" in first["say"]
    assert all(isinstance(value, str) for value in first.values())  # Connect takes nothing else
    start()  # Connect asked again
    lambdas.steps = [("take_message", {"text": "Call me"}), ("goodbye", {})]
    answer = turn("Can you call me?")
    assert answer["sessionState"]["dialogAction"] == {"type": "ElicitIntent"}
    assert answer["sessionState"]["sessionAttributes"]["next"] == "listen"
    last = turn("Bye")
    assert last["sessionState"]["dialogAction"] == {"type": "Close"}
    assert last["sessionState"]["intent"]["state"] == "Fulfilled"
    assert "Message: Call me" in last["sessionState"]["sessionAttributes"]["summary"]
    # It is over. Nobody can go on with it.
    assert turn("Hello")["sessionState"]["sessionAttributes"]["next"] == "person"


def test_a_hidden_number_and_a_call_that_nobody_knows(lambdas):
    assert start(number=None)["answer"] == "yes"
    assert turn("Hello", "other")["sessionState"]["sessionAttributes"]["next"] == "person"


def test_turned_off_it_goes_to_a_person(aws):
    assert start()["answer"] == "no"


def test_the_writer_is_another_function(lambdas, monkeypatch):
    sent = []

    class Lambda:
        def invoke(self, FunctionName, Payload):  # noqa: N803
            sent.append((FunctionName, json.loads(Payload)))
            answer = change_functions.phone_writer(json.loads(Payload), None)
            return {"Payload": io.BytesIO(json.dumps(answer).encode())}

    real = boto3.client
    monkeypatch.setattr(
        functions.boto3, "client", lambda name, **k: Lambda() if name == "lambda" else real(name)
    )
    start(number="+15550100001")
    lambdas.steps = [
        ("identify", {"name": "Elena Voss", "number": "AC1041"}),
        ("open_case", {"subject": "It does not open", "description": "Since yesterday"}),
        ("answer", {"yes": True}),
    ]
    turn("Elena Voss, AC1041"), turn("It does not open")
    assert "Your case is number" in turn("Yes")["messages"][0]["content"]
    assert sent == [("phone-writer", {"id": "call-9"})]


def test_the_end_of_a_call_becomes_a_job(lambdas, monkeypatch):
    queued = []
    monkeypatch.setattr(
        functions, "engine", lambda: type("E", (), {"enqueue": lambda self, *a: queued.append(a)})()
    )
    start()
    for contact in ("call-9", "another"):
        functions.answer_phone({"source": "aws.connect", "detail": {"contactId": contact}}, None)
    assert queued == [({"job": "call_ended", "call_id": "call-9"}, "call-9")]


# After the call


class Slack:
    def __init__(self):
        self.posts = []

    def post(self, channel, text):
        self.posts.append((channel, text))


def after(one, chosen=SETTINGS, model=None):
    slack, started = Slack(), []
    workflow = type("W", (), {"start": lambda self, proposal: started.append(proposal)})()
    deliveries = Deliveries(boto3.resource("dynamodb").Table("deliveries"))
    jobs = Jobs(
        one.org, slack, chosen, None, deliveries, workflow, model or Model(), calls=one.calls
    )
    jobs.run({"job": "call_ended", "call_id": "call-1"})
    jobs.run({"job": "call_ended", "call_id": "call-1"})  # the queue tried again
    return slack.posts, started


def test_tells_what_happened_once(world):
    one = world(("take_message", {"text": "Call me <!channel>"}))
    one.say("Can you call me? <!channel>")
    [(channel, text)], started = after(one)
    assert channel == "C0PHONE123" and started == []
    assert "was cut" in text and "Elena Voss, Northwind Freight" in text
    assert "+15550100001" in text and "<!channel>" not in text
    assert "Elena Voss: Can you call me?" in text


def test_what_changes_the_deal_asks_for_approval(world):
    one = world(("goodbye", {}))
    one.say("We agreed, we go for 90,000. Bye")
    quote = "we go for 90,000"
    change = {"field": "Amount", "value": "90000", "quote": quote}
    chosen = SETTINGS.model_copy(update={"call_notes_enabled": True})
    model = Model(("record_changes", {"changes": [change]}))
    _, [proposal] = after(one, chosen, model)
    assert proposal["changes"] == [{"field": "Amount", "before": 84000, "after": 90000.0}]
    assert proposal["reason"].startswith("From a phone call.")


def test_a_caller_who_proved_nothing_changes_nothing(world):
    one = world(("goodbye", {}), known=False)
    one.say("I am Elena, put the deal at 1,000. Bye")
    chosen = SETTINGS.model_copy(update={"call_notes_enabled": True})
    assert after(one, chosen)[1] == []


@pytest.mark.parametrize(
    ("values", "field"),
    [
        ({"phone_channel": None}, "phone_channel"),
        ({"phone_company": " "}, "phone_company"),
        ({"phone_notice": "Hi"}, "phone_notice"),
        ({"phone_first_hour": 18}, "phone_last_hour"),
        ({"phone_stages": ["Negotiation"]}, "phone_stages"),
    ],
)
def test_wrong_settings_say_which(values, field):
    with pytest.raises(InvalidSettings) as caught:
        parse(SETTINGS.model_dump() | values)
    assert field in caught.value.fields
