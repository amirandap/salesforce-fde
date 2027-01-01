"""A phone call with a customer, one turn at a time.

The model only says what the caller asks for. This code decides what can be done and writes every
sentence that carries a fact, so nobody hears about a booking that Salesforce did not confirm.

The phone number helps to find the contact and proves nothing: anyone can show any number. Nothing
of an account is said before the caller gives their name and the number that only they know.
"""

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from difflib import SequenceMatcher
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field, ValidationError

from . import crm, telemetry
from .call_notes import Kind
from .client import SalesforceClient, SalesforceError
from .llm import Model, ModelError
from .prompts import load

MOST_TRIES = 3  # in a call
MOST_TRIES_A_DAY = 9  # from the same number
MOST_TURNS = 40
KEEP_DAYS = 30
NOTES = Kind(
    "call_notes", "notes", "From a phone call.", "Day of the call", "The call changes nothing in"
)
_DOWN = (SalesforceError, httpx.HTTPError)
# What a question of the model cannot carry. Facts and promises are written here.
_CLAIM = re.compile(
    r"\d|https?:|www\.|\b(booked|scheduled|created|opened|confirmed|cancell?ed|changed|done|sent"
    r"|fixed|refund\w*|guarantee\w*|promise\w*|your (deal|order|contract|account) (is|has|was))\b",
    re.I,
)

ELSE = "Is there anything else?"
SORRY = "Sorry, I did not get that. Could you say it in another way?"


class AskAgain(BaseModel):
    """Ask the caller for what is missing or was not clear."""

    question: str = Field(max_length=160)


class Identify(BaseModel):
    """The caller says who they are."""

    name: str = Field("", max_length=100)
    number: str = Field("", max_length=40, description="Account number or postal code")


class LookUp(BaseModel):
    """Something of their own account."""

    what: Literal["meetings", "deal", "cases"]


class OpenCase(BaseModel):
    """A problem or a request for the team."""

    subject: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=3, max_length=2000)


class Book(BaseModel):
    """A meeting with the person who takes care of their account."""

    topic: str = Field("", max_length=120)
    day: str = Field("", max_length=10, description="YYYY-MM-DD")
    at: str = Field("", max_length=5, description="HH:MM")


class YesOrNo(BaseModel):
    """The answer to the question that is waiting."""

    yes: bool


class Message(BaseModel):
    """Something to pass on to a person."""

    text: str = Field(min_length=2, max_length=1000)


class Outside(BaseModel):
    """Something that cannot be told or done here."""


class Person(BaseModel):
    """They need a person."""

    reason: str = Field("", max_length=200)


class Goodbye(BaseModel):
    """They need nothing else."""


STEPS: dict[str, type[BaseModel]] = {
    "ask_again": AskAgain,
    "identify": Identify,
    "look_up": LookUp,
    "open_case": OpenCase,
    "book": Book,
    "answer": YesOrNo,
    "take_message": Message,
    "outside": Outside,
    "person": Person,
    "goodbye": Goodbye,
}
TOOLS = [
    {
        "name": name,
        "description": step.__doc__,
        "inputSchema": {"json": {**step.model_json_schema(), "additionalProperties": False}},
    }
    for name, step in STEPS.items()
]


@dataclass(frozen=True)
class Rules:
    """From the settings page."""

    timezone: str = "America/New_York"
    proof: Literal["account_number", "postal_code"] = "account_number"
    first_hour: int = 9
    last_hour: int = 17
    minutes: int = 30
    stages: tuple[str, ...] = ()  # "Negotiation/Review = We are finishing the contract"

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def proof_name(self) -> str:
        return self.proof.replace("_", " ")

    def open_at(self, moment: datetime) -> bool:
        here = moment.astimezone(self.zone)
        return here.weekday() < 5 and self.first_hour <= here.hour < self.last_hour


class Known(BaseModel):
    """A contact who proved who they are."""

    id: str
    name: str
    account_id: str
    account: str
    owner_id: str
    owner: str


class Record(BaseModel):
    """What the caller said yes to. The function that writes reads it from the table."""

    table: Literal["Case", "Event"]
    subject: str
    description: str = ""
    start: str = ""
    end: str = ""


class Call(BaseModel):
    """Everything about one call. It lives in the table between one turn and the next."""

    id: str
    number: str = ""
    started: str
    turns: list[tuple[Literal["caller", "assistant"], str]] = []
    known: Known | None = None
    said_name: str = ""
    said_number: str = ""
    tries: int = 0
    wanted: list = []  # the step that had to wait until the caller proved who they are
    pending: Record | None = None  # waits for a yes
    confirmed: Record | None = None  # has its yes
    writing: bool = False  # a Record has a result when this is false again
    unclear: int = 0
    next_is_message: bool = False
    done: list[str] = []
    messages: list[str] = []
    ended: Literal["", "goodbye", "person", "message"] = ""
    reason: str = ""

    def transcript(self) -> str:
        who = {"caller": self.known.name if self.known else "Caller", "assistant": "Assistant"}
        return "\n".join(f"{who[side]}: {text}" for side, text in self.turns)

    def summary(self) -> str:
        """For the person who takes the call, and for the message when it ends."""
        who = f"{self.known.name}, {self.known.account}" if self.known else "Not identified"
        lines = [who, *self.done, *(f"Message: {text}" for text in self.messages)]
        if self.reason:
            lines.append(f"Why: {self.reason}")
        return ". ".join(line.rstrip(".") for line in lines)


class Calls:
    """The table of calls. They are forgotten after KEEP_DAYS."""

    def __init__(self, table: Any):
        self._table = table

    def get(self, call_id: str) -> Call | None:
        item = self._table.get_item(Key={"id": call_id}, ConsistentRead=True).get("Item")
        return Call.model_validate_json(item["call"]) if item else None

    def save(self, call: Call) -> None:
        end = int(datetime.now(UTC).timestamp()) + KEEP_DAYS * 86400
        item = {"id": call.id, "call": call.model_dump_json(), "expires_at": end}
        self._table.put_item(Item=item)

    def failed(self, number: str, day: date) -> int:
        """Counts one more wrong answer from a number, and returns how many there are."""
        counted = self._table.update_item(
            Key={"id": f"wrong {number or 'hidden'} {day}"},
            UpdateExpression="ADD times :one SET expires_at = :end",
            ExpressionAttributeValues={
                ":one": 1,
                ":end": int(datetime.now(UTC).timestamp()) + 2 * 86400,
            },
            ReturnValues="UPDATED_NEW",
        )
        return int(counted["Attributes"]["times"])

    def wrong(self, number: str, day: date) -> int:
        key = {"id": f"wrong {number or 'hidden'} {day}"}
        return int(self._table.get_item(Key=key).get("Item", {}).get("times", 0))


@dataclass
class Line:
    """Answers one turn. `write` gives the confirmed record to the function that can write."""

    salesforce: SalesforceClient
    model: Model
    calls: Calls
    rules: Rules
    write: Callable[[str], str]
    now: datetime

    def turn(self, call: Call, said: str) -> str:
        """What to say. When `call.ended` is set, it is the last thing."""
        said = " ".join(said.split())[:1000]
        call.turns.append(("caller", said))
        with telemetry.operation("phone.turn") as record:
            text = self._answer(call, said, record)
            record["ended"] = call.ended
        call.turns.append(("assistant", text))
        self.calls.save(call)
        return text

    def _answer(self, call: Call, said: str, record: dict) -> str:
        if call.writing:  # the last turn stopped halfway, so nobody knows how it ended
            call.writing, call.confirmed = False, None
            return self._message_next(call, "I could not confirm the last thing you asked for.")
        if call.next_is_message and said:
            call.next_is_message = False
            return self._take(call, said)
        if len(call.turns) > 2 * MOST_TURNS:
            return self._person(call, "The call is long")
        if not said:
            return self._unclear(call, "I did not hear you. Could you say it again?")
        try:
            name, step = self._understand(call)
        except ModelError:
            record["problem"] = "model"
            return self._unclear(call, "Sorry, could you say that again?")
        record["step"] = name
        if name == "ask_again":
            question = step.question.strip()
            return self._unclear(call, SORRY if _CLAIM.search(question) else question or SORRY)
        call.unclear = 0
        try:
            return self._do(call, name, step)
        except _DOWN:
            record["problem"] = "salesforce"
            return self._message_next(call, "I cannot see our system right now.")

    def _understand(self, call: Call) -> tuple[str, Any]:
        here = self.now.astimezone(self.rules.zone)
        talk = "\n".join(f"{side}: {text}" for side, text in call.turns[-13:])
        text = (
            f"Now: {here:%A, %Y-%m-%d, %H:%M}\n"
            f"The caller proved who they are: {'yes' if call.known else 'no'}\n"
            f"The number that proves it: {self.rules.proof_name}\n"
            f"Question waiting for a yes or a no: {_question(call.pending) or 'none'}\n\n"
            f"<call>\n{talk}\n</call>"
        )
        answer = self.model.ask("phone_turn", load("phone_turn"), text, TOOLS)
        if len(answer) != 1 or answer[0].name not in STEPS:
            raise ModelError("The model did not answer in the expected form")
        try:
            return answer[0].name, STEPS[answer[0].name].model_validate(answer[0].input)
        except ValidationError:
            raise ModelError("The model did not answer in the expected form") from None

    def _do(self, call: Call, name: str, step: Any) -> str:
        if name == "answer":
            if call.pending:
                return self._confirmed(call) if step.yes else self._declined(call)
            if step.yes:
                return "What do you need?"
            name = "goodbye"  # the answer to "is there anything else?"
        # Anything else leaves the question behind. A late "yes" cannot bring it back.
        call.pending = None
        if name == "identify":
            return self._identify(call, step)
        if name in ("look_up", "open_case", "book") and not call.known:
            call.wanted = [name, step.model_dump()]
            return self._ask_who(call)
        if name == "look_up":
            return f"{getattr(self, f'_{step.what}')(call.known)} {ELSE}"
        if name == "open_case":
            call.pending = Record(table="Case", subject=step.subject, description=step.description)
            return _question(call.pending)
        if name == "book":
            return self._book(call, step)
        if name == "take_message":
            return self._take(call, step.text)
        if name == "outside":
            return (
                "I can only help with your own account. "
                "I can also take a message for the team. What do you prefer?"
            )
        if name == "person":
            return self._person(call, step.reason or "They asked for a person")
        call.ended = "goodbye"
        return "Thank you for calling. Goodbye."

    # Who is calling

    def _ask_who(self, call: Call) -> str:
        if self._locked(call):
            return self._person(call, "They could not prove who they are")
        missing = [
            words
            for said, words in (
                (call.said_name, "your full name"),
                (call.said_number, f"your {self.rules.proof_name}"),
            )
            if not said
        ]
        return f"To look at your account I need {' and '.join(missing)}. Could you tell me?"

    def _locked(self, call: Call) -> bool:
        here = self.now.astimezone(self.rules.zone).date()
        return call.tries >= MOST_TRIES or self.calls.wrong(call.number, here) >= MOST_TRIES_A_DAY

    def _identify(self, call: Call, step: Identify) -> str:
        if call.known:
            return f"Thank you, I have your account open. {ELSE}"
        call.said_name = step.name.strip() or call.said_name
        call.said_number = step.number.strip() or call.said_number
        if self._locked(call) or not (call.said_name and call.said_number):
            return self._ask_who(call)
        found = self._match(call)
        name, number, call.said_name, call.said_number = (
            call.said_name,
            call.said_number,
            "",
            "",
        )
        if len(found) != 1:
            call.tries += 1
            self.calls.failed(call.number, self.now.astimezone(self.rules.zone).date())
            if self._locked(call):
                return self._person(call, "They could not prove who they are")
            # The same words whatever failed. Saying which one would help to guess the other.
            return (
                f"I could not find an account with {name} and {_spell(number)}. "
                f"Could you repeat your full name and your {self.rules.proof_name}?"
            )
        one = found[0]
        call.known = Known(
            id=one["Id"],
            name=one["Name"],
            account_id=one["AccountId"],
            account=one["Account"],
            owner_id=one["OwnerId"],
            owner=one["Owner"] or "the team",
        )
        hello = f"Thank you, {one['Name']}."
        if call.wanted:
            name, values = call.wanted
            call.wanted = []
            return f"{hello} {self._do(call, name, STEPS[name].model_validate(values))}"
        return f"{hello} What do you need?"

    def _match(self, call: Call) -> list[dict]:
        """The contacts that have the name and the number that the caller said."""
        proof = _bare(call.said_number)
        found = crm.find_contacts_by_phone(self.salesforce, call.number)
        if not found and self.rules.proof == "account_number":
            # Many people call from a phone that is not in Salesforce. A postal code is no secret,
            # so that one counts only together with a phone that is.
            found = crm.find_contacts_by_account_number(self.salesforce, call.said_number)
        field = {"account_number": "AccountNumber", "postal_code": "BillingPostalCode"}
        column = f"Account{field[self.rules.proof]}"
        return [
            one
            for one in found
            if one["AccountId"]
            and len(proof) >= 4
            and _bare(one[column]) == proof
            and _same_name(call.said_name, one["Name"])
        ]

    # What Salesforce says

    def _meetings(self, known: Known) -> str:
        found = crm.list_meetings_with(self.salesforce, known.id, self.now)
        if not found:
            return "You have no meetings with us in the next weeks."
        # The subject stays out. The team writes it for itself.
        when = [
            f"{_say(crm.moment(one['StartDateTime']), self.rules.zone)} with {one['Owner']}"
            for one in found[:3]
        ]
        return f"You have {_count(len(found), 'meeting')}: {'; '.join(when)}."

    def _deal(self, known: Known) -> str:
        found = crm.list_opportunities(self.salesforce, account_id=known.account_id)
        if not found:
            return "There is nothing open with your account right now."
        told = dict(_pair(line) for line in self.rules.stages)
        # The stage and the next step are words of the sales team. Only what it chose is said.
        lines = [
            f"{one['Name']}: {told.get(one['StageName'], 'we are working on it')}. "
            f"{one['Owner']} takes care of it."
            for one in found[:3]
        ]
        return " ".join(lines)

    def _cases(self, known: Known) -> str:
        found = crm.list_open_cases_of(self.salesforce, known.id)
        if not found:
            return "You have no open cases."
        lines = [
            f"number {_spell(one['CaseNumber'].lstrip('0'))}, {one['Subject']}, "
            f"from {_day(crm.moment(one['CreatedDate']).astimezone(self.rules.zone).date())}"
            for one in found[:3]
        ]
        return f"You have {_count(len(found), 'open case')}: {'; '.join(lines)}."

    # What changes something

    def _book(self, call: Call, step: Book) -> str:
        rules, here = self.rules, self.now.astimezone(self.rules.zone)
        try:
            day = date.fromisoformat(step.day) if step.day else None
            at = time.fromisoformat(step.at) if step.at else None
        except ValueError:
            return "Sorry, which day and what time would you like?"
        if not day:
            return "Which day would you like, and at what time?"
        if day.weekday() > 4 or not here.date() <= day <= here.date() + timedelta(days=60):
            return "I can book from Monday to Friday, in the next two months. Which day is good?"
        busy = crm.list_busy(self.salesforce, call.known.owner_id, *_whole(day, rules))
        free = free_times(day, busy, rules, self.now)
        if not free:
            return f"{call.known.owner} has no free time on {_day(day)}. Is another day good?"
        start = at and datetime.combine(day, at.replace(tzinfo=None), rules.zone)
        if start not in free:
            near = sorted(free, key=lambda one: abs(one - start) if start else one)[:3]
            times = ", ".join(_hour(one) for one in sorted(near))
            taken = f"{_hour(start)} is not possible. " if start else ""
            return (
                f"{taken}On {_day(day)} {call.known.owner} is free at {times}. Which one is good?"
            )
        call.pending = Record(
            table="Event",
            subject=step.topic or f"Call with {call.known.account}",
            start=start.isoformat(),
            end=(start + timedelta(minutes=rules.minutes)).isoformat(),
        )
        return _question(call.pending)

    def _confirmed(self, call: Call) -> str:
        record = call.confirmed = call.pending
        call.pending, call.writing = None, True
        self.calls.save(call)  # what was said yes to, before anyone can write it
        try:
            result = self.write(call.id)
        except Exception as error:  # whatever it was, the caller is waiting
            telemetry.report("phone", "write failed", calls=1)
            result = f"unknown {type(error).__name__}"
        call.confirmed, call.writing = None, False
        status, _, detail = result.partition(" ")
        if status == "saved":
            if record.table == "Case":
                call.done.append(f"Opened case {detail}: {record.subject}")
                return f"Done. Your case is number {_spell(detail.lstrip('0'))}. {ELSE}"
            when = _say(datetime.fromisoformat(record.start), self.rules.zone)
            call.done.append(f"Booked {when} with {call.known.owner}: {record.subject}")
            return f"Done. You have a meeting with {call.known.owner} on {when}. {ELSE}"
        if status == "taken":
            return "Someone just took that time. Which other time is good?"
        what = "open the case" if record.table == "Case" else "book the meeting"
        call.messages.append(f"Could not {what}, look whether it is there: {_question(record)}")
        call.ended = "message"
        return (
            f"I could not {what}, so please do not count on it. "
            "I wrote down what you need and someone will call you. Goodbye."
        )

    def _declined(self, call: Call) -> str:
        call.pending = None
        return "All right, I did not do it. What would you like to change?"

    # To a person

    def _take(self, call: Call, text: str) -> str:
        call.messages.append(text)
        return f"I wrote it down, and someone will call you back. {ELSE}"

    def _message_next(self, call: Call, why: str) -> str:
        call.next_is_message, call.pending = True, None
        return f"{why} Tell me what you need and your phone number, and someone will call you back."

    def _person(self, call: Call, reason: str) -> str:
        call.reason = reason
        if self.rules.open_at(self.now):
            call.ended = "person"
            return "I will put you through to a person. One moment, please."
        return self._message_next(call, "There is nobody here right now.")

    def _unclear(self, call: Call, text: str) -> str:
        call.unclear += 1
        if call.unclear < 3:
            return text
        call.unclear = 0
        if call.reason:  # it was tried already
            call.ended = "message"
            return "I am sorry, I cannot hear you well. Someone will call you back. Goodbye."
        return self._person(call, "It was not possible to understand them")


def free_times(day: date, busy: list[dict], rules: Rules, now: datetime) -> list[datetime]:
    """Where a meeting fits in the working hours of a day, at least one hour from now."""
    taken = []
    for one in busy:
        start, end = crm.moment(one["StartDateTime"]), crm.moment(one["EndDateTime"])
        if one["IsAllDayEvent"]:  # Salesforce writes those as midnight UTC, whatever the zone
            start = datetime.combine(start.date(), time(), rules.zone)
            end = datetime.combine(end.date() + timedelta(days=1), time(), rules.zone)
        taken.append((start, end))
    found, at = [], datetime.combine(day, time(rules.first_hour), rules.zone)
    length = timedelta(minutes=rules.minutes)
    close = datetime.combine(day, time(), rules.zone) + timedelta(hours=rules.last_hour)
    while at + length <= close:
        clash = any(start < at + length and at < end for start, end in taken)
        if not clash and at >= now + timedelta(hours=1):
            found.append(at)
        at += length
    return found


def write(client: SalesforceClient, call: Call, rules: Rules) -> str:
    """Save what the caller said yes to, once, and read it back. Returns "saved NUMBER", "taken",
    "refused" or "unknown"."""
    record, known = call.confirmed, call.known
    if not (record and known and call.writing):
        raise PermissionError("Nobody said yes to this")
    # It only counts at the very end, where nothing that the caller said can be.
    mark = f"Phone call {call.id} {len(call.turns)}"
    values = {
        "Subject": record.subject[:255],
        "Description": f"{record.description}\n\n{mark}".strip(),
        "OwnerId": known.owner_id,
    }
    if record.table == "Case":
        del values["OwnerId"]  # the assignment rules of the team decide
        values |= {"ContactId": known.id, "AccountId": known.account_id, "Origin": "Phone"}
    else:
        start, end = (datetime.fromisoformat(one) for one in (record.start, record.end))
        values |= {
            "WhoId": known.id,
            "WhatId": known.account_id,
            "StartDateTime": f"{start.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
            "EndDateTime": f"{end.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
        }

    def saved() -> str | None:
        since = datetime.fromisoformat(call.started) - timedelta(hours=1)
        fields = ("Description", "CaseNumber") if record.table == "Case" else ("Description",)
        found = crm.list_of_contact(client, record.table, known.id, since, fields)
        for one in found:
            if (one["Description"] or "").rstrip().endswith(mark):
                return f"saved {one.get('CaseNumber') or one['Id']}"
        return None

    try:
        if done := saved():
            return done
        if record.table == "Event":
            busy = crm.list_busy(client, known.owner_id, *_whole(start.date(), rules))
            if start not in free_times(start.date(), busy, rules, start - timedelta(hours=1)):
                return "taken"
        client.create(record.table, values)
    except SalesforceError as error:
        if error.status in (400, 403, 404):
            return "refused"
        return _look_again(saved)
    except httpx.HTTPError:
        return _look_again(saved)
    return _look_again(saved)


def _look_again(saved: Callable[[], str | None]) -> str:
    """The answer can get lost after the record was saved."""
    try:
        return saved() or "unknown"
    except _DOWN:
        return "unknown"


def notice(text: str, by_area: list[str], recorded: bool, number: str) -> str:
    """What the law asks to say first. Each state has its own, and the area code is all there is
    to know it: with a hidden number, or one from elsewhere, the general one is said."""
    digits = _digits(number)
    area = digits[1:4] if len(digits) == 11 and digits.startswith("1") else ""
    for line in by_area:
        codes, words = _pair(line)
        if area and area in re.findall(r"\d{3}", codes):
            text = words
            break
    return f"{text} This call is recorded." if recorded else text


def _question(record: Record | None) -> str:
    if not record:
        return ""
    if record.table == "Case":
        return f"I will open a case about this: {record.subject.rstrip('.')}. Is that right?"
    start = datetime.fromisoformat(record.start)
    return f"A meeting on {_day(start.date())} at {_hour(start)}. Is that right?"


def _whole(day: date, rules: Rules) -> tuple[datetime, datetime]:
    """A day, with the one before and the one after for what has no time zone."""
    start = datetime.combine(day, time(), rules.zone)
    return start - timedelta(days=1), start + timedelta(days=2)


def _pair(line: str) -> tuple[str, str]:
    left, _, right = line.partition("=")
    return left.strip(), right.strip()


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _bare(text: str | None) -> str:
    return re.sub(r"[\W_]", "", text or "").upper()


def _spell(text: str) -> str:
    """One by one, or the voice reads 104 as a hundred and four."""
    return " ".join(_bare(text))


def _same_name(said: str, name: str) -> bool:
    """Speech spells names in its own way, so the last name only has to sound close."""
    spoken, real = _words(said), _words(name)
    if len(spoken) < 2 or not real:
        return False

    def close(one: str) -> bool:
        return any(SequenceMatcher(None, one, other).ratio() >= 0.75 for other in spoken)

    return close(real[-1]) and close(real[0])


def _words(text: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", text.replace("'", "").replace("’", ""))
    return re.findall(
        r"[^\W\d_]+", "".join(c for c in plain if not unicodedata.combining(c)).lower()
    )


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


def _day(day: date) -> str:
    return f"{day:%A, %B} {day.day}"


def _hour(moment: datetime) -> str:
    minutes = f":{moment:%M}" if moment.minute else ""
    return f"{moment.hour % 12 or 12}{minutes} {'AM' if moment.hour < 12 else 'PM'}"


def _say(moment: datetime, zone: ZoneInfo) -> str:
    here = moment.astimezone(zone)
    return f"{_day(here.date())} at {_hour(here)}"


def lex_answer(event: dict, text: str, ended: str, summary: str = "") -> dict:
    """The form that Amazon Lex expects. The flow of the call reads `next` when it is over."""
    state = event["sessionState"]
    attributes = {**(state.get("sessionAttributes") or {})}
    attributes |= {"next": ended or "listen", "summary": summary[:1000]}
    answer = {"sessionAttributes": attributes, "dialogAction": {"type": "ElicitIntent"}}
    if ended:
        answer["dialogAction"] = {"type": "Close"}
        answer["intent"] = {**state["intent"], "state": "Fulfilled"}
    return {"sessionState": answer, "messages": [{"contentType": "PlainText", "content": text}]}


def connect_answer(answer: str, say: str, record: bool) -> dict:
    """Amazon Connect takes only text in each value."""
    ask = "How can I help you?"
    return {"answer": answer, "say": say, "ask": ask, "record": "yes" if record else "no"}
