"""Call notes to a proposed update. The model reads, this code decides what can be proposed.

Every value needs a passage of the notes behind it, copied word for word. What does not pass is
left out and reported, never fixed up.
"""

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field, ValidationError

from . import changes, crm
from .changes import FIELDS, Proposal
from .client import SalesforceClient
from .llm import Model, ModelError
from .prompts import load

MOST_TEXT = 20_000  # characters, well over an hour of notes
_NUMBER = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(thousand|million|[km])?\b", re.I)
# What a next step taken from an email cannot carry: somebody would follow it.
_POINTS_OUT = re.compile(r"https?:|www\.|\S@\S|\b[\w-]+\.[a-z]{2,}/", re.I)
_TIMES = {"k": 1_000, "thousand": 1_000, "m": 1_000_000, "million": 1_000_000}


@dataclass(frozen=True)
class Kind:
    """What is read: its prompt, and how to speak about it."""

    prompt: str
    name: str
    from_what: str
    day: str
    nothing: str


NOTES = Kind(
    "call_notes", "notes", "From call notes.", "Day of the call", "The notes change nothing in"
)
EMAIL = Kind(
    "customer_email", "email", "From an email.", "Day of the email", "The email changes nothing in"
)


class Found(BaseModel):
    field: Literal["StageName", "NextStep", "CloseDate", "Amount"]
    value: str = Field(min_length=1, max_length=255)
    quote: str = Field(min_length=3, max_length=400)


class Answer(BaseModel):
    changes: list[Found] = Field(max_length=len(FIELDS))


class Reading(TypedDict):
    proposal: Proposal
    left_out: list[str]


TOOL = {
    "name": "record_changes",
    "description": "Record what the call changes in the opportunity.",
    "inputSchema": {"json": Answer.model_json_schema()},
}


def propose(
    client: SalesforceClient,
    model: Model,
    opportunity_id: str,
    notes: str,
    requested_by: str,
    kind: Kind = NOTES,
) -> Reading:
    """Nothing is written. The proposal still needs a person."""
    deal = crm.get_opportunity(client, opportunity_id)
    if deal["IsClosed"]:
        raise ValueError(f"{deal['Name']} is closed")
    stages = crm.list_open_stages(client)
    prompt = load(kind.prompt)
    answer = _ask(model, kind, prompt, _request(deal, stages, notes, kind))

    values: dict[str, Any] = {}
    quotes, left_out = [], []
    for found in answer.changes:
        name = FIELDS[found.field]
        try:
            if found.field in values:
                raise ValueError("there is more than one value")
            if plain(found.quote) not in plain(notes):
                raise ValueError(f"the quote is not in the {kind.name}")
            value = _value(found, stages)
            if kind is EMAIL and found.field == "NextStep" and _POINTS_OUT.search(str(value)):
                raise ValueError("it has a link or an address")
        except ValueError as problem:
            left_out.append(f"{name}: {problem}")
            continue
        values[found.field] = value
        if value != deal[found.field]:
            quotes.append(f"{name}: “{found.quote.strip()}”")
    if not quotes:
        reasons = f" Left out: {'; '.join(left_out)}." if left_out else ""
        raise ValueError(f"{kind.nothing} {deal['Name']}.{reasons}")
    proposal = changes.propose(
        client,
        deal["Id"],
        reason=f"{kind.from_what} " + " ".join(quotes),
        requested_by=requested_by,
        stage=values.get("StageName"),
        next_step=values.get("NextStep"),
        close_date=values.get("CloseDate"),
        amount=values.get("Amount"),
        source=prompt.id,
    )
    return {"proposal": proposal, "left_out": left_out}


def _ask(model: Model, kind: Kind, prompt, text: str) -> Answer:
    calls = model.ask(kind.prompt, prompt, text, [TOOL])
    if len(calls) != 1 or calls[0].name != TOOL["name"]:
        raise ModelError("The model did not answer in the expected form")
    try:
        return Answer.model_validate(calls[0].input)
    except ValidationError:
        # The original error quotes the notes, so it stops here.
        raise ModelError("The model did not answer in the expected form") from None


def _request(deal: dict, stages: list[str], notes: str, kind: Kind) -> str:
    now = "\n".join(f"{field}: {deal[field] or '(empty)'}" for field in FIELDS)
    return (
        f"{kind.day}: {date.today():%A, %Y-%m-%d}\n\n"
        f"Opportunity: {deal['Name']}\n{now}\n\n"
        f"Stages: {', '.join(stages)}\n\n"
        f"<{kind.name}>\n{notes}\n</{kind.name}>"
    )


def _value(found: Found, stages: list[str]) -> str | date | float:
    text = found.value.strip()
    if found.field == "StageName":
        if text not in stages:
            raise ValueError(f"{text} is not an open stage")
        return text
    if found.field == "CloseDate":
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise ValueError(f"{text} is not a date") from None
        if day < date.today():
            raise ValueError(f"{day} already passed")
        return day
    if found.field == "Amount":
        try:
            amount = float(text)
        except ValueError:
            raise ValueError(f"{text} is not an amount") from None
        if amount not in amounts(found.quote):
            raise ValueError("the quote does not say that number")
        return amount
    return text


def amounts(text: str) -> set[float]:
    """Every number in a passage, reading 110k and 1.2 million as people do."""
    return {
        round(float(number.replace(",", "")) * _TIMES.get(unit.lower(), 1), 2)
        for number, unit in _NUMBER.findall(text)
    }


def plain(text: str) -> str:
    """Spacing, case and curly quotes are not a difference."""
    text = text.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"'})
    return " ".join(text.split()).casefold()
