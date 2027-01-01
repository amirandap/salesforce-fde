"""An email of a customer to what it proposes, or to a person with the reason.

The email arrives already checked: who sent it, which mailbox, once. Here it is matched with one
contact, one account and one open deal. When any of them is in doubt nobody guesses.

Its text is from outside and can hold orders, so what can come out of it is fixed here:

- the route of the mailbox decides the kind of proposal: a change, or a case
- every Id comes from a query by the verified sender, and the channels from the settings
- a model fills at most four fields of a deal, or says yes or no to a case. Nothing else it says
  is used
- a person approves each proposal, and only the fields of RECORDS are written
"""

import hashlib
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import call_notes, crm
from .call_notes import EMAIL
from .case_triage import sensitive
from .changes import Proposal
from .client import SalesforceClient, SalesforceError
from .llm import Model, ModelError
from .prompts import load

PERSON = "person"
# What can be done with the emails of a mailbox. Only one of them opens a case, and a mailbox that
# Salesforce already watches has its own, so one email never becomes two cases.
ROUTES = {
    "call_to_crm": "a change in the open deal of the customer",
    "case_triage": "a new case, for a mailbox without Email-to-Case",
    "email_to_case": "nothing, Salesforce already opens the case",
    PERSON: "a message in the channel",
}
# The only fields of a new record.
RECORDS = {
    "Task": ("Subject", "Description", "Status", "TaskSubtype", "ActivityDate", "WhoId", "WhatId"),
    "Case": ("Subject", "Description", "Origin", "ContactId", "AccountId"),
}
MOST_LOGGED = 8_000  # characters of an email in an activity


class Attachment(BaseModel):
    name: str


class Mail(BaseModel):
    """What this project uses of the message that the intake of email leaves in the queue.
    contract/ has all of it."""

    model_config = ConfigDict(frozen=True, populate_by_name=True)

    id: Annotated[str, Field(pattern=r"^[0-9a-f]{32,64}$")]
    route: str
    reason: str | None = None
    sender: str = Field(alias="from", max_length=320)
    verified: bool
    subject: str
    text: str
    text_cut: bool = False
    received_at: AwareDatetime
    attachments: list[Attachment] = []

    @field_validator("subject", "text")
    @classmethod
    def _visible(cls, text: str) -> str:
        """Without the characters that a screen does not show. The model and the person who
        approves have to read the same."""
        return "".join(
            one for one in text if one in "\n\r\t" or unicodedata.category(one) not in _UNSEEN
        )


_UNSEEN = {"Cc", "Cf", "Co", "Cn"}


class Request(BaseModel):
    asks: bool
    quote: str = Field(min_length=3, max_length=400)


REQUEST = {
    "name": "record_request",
    "description": "Record whether the email asks for support.",
    "inputSchema": {"json": Request.model_json_schema()},
}


class NeedsPerson(Exception):
    """Says why, in words for the channel."""


def work_out(
    client: SalesforceClient, model: Model, mail: Mail, activities: bool
) -> tuple[list[Proposal], list[str]]:
    """What the email proposes, and why a person has to look at it. Nothing is written."""
    if mail.route == "email_to_case":
        return [], []
    steps = [lambda: propose_activity(client, mail)] if activities else []
    if mail.route == "case_triage":
        steps.append(lambda: propose_case(client, model, mail))
    else:  # one without a route of this project gets its reason from there
        steps.append(lambda: propose(client, model, mail))
    proposals, problems = [], []
    for step in steps:
        try:
            proposals.append(step())
        except NeedsPerson as problem:
            problems.append(str(problem))
    return proposals, list(dict.fromkeys(problems))


def propose(client: SalesforceClient, model: Model, mail: Mail) -> Proposal:
    """Nothing is written. Raises NeedsPerson when there is no single clear change."""
    people = _people(client, mail)
    deal = _only_deal(people[0], _deals(client, people))
    text = newest(mail.text)
    if mail.text_cut or len(text) > call_notes.MOST_TEXT:
        raise NeedsPerson(f"It is too long to read for {deal['Name']}")
    try:
        reading = call_notes.propose(
            client, model, deal["Id"], f"Subject: {mail.subject}\n\n{text}", mail.sender, EMAIL
        )
    except ModelError:
        raise NeedsPerson(f"It could not be read for {deal['Name']}") from None
    except ValueError as problem:  # it changes nothing, or what it says does not hold up
        raise NeedsPerson(str(problem)) from None
    proposal = reading["proposal"]
    if reading["left_out"]:
        proposal["reason"] += f" Left out: {'; '.join(reading['left_out'])}."
    if mail.attachments:
        names = ", ".join(file.name for file in mail.attachments[:5])
        proposal["reason"] += f" Not read: {names}."
    # The same email proposes the same id, so a repeated message starts nothing.
    return {**proposal, "id": mail.id[:32]}


def propose_activity(client: SalesforceClient, mail: Mail) -> Proposal:
    """A task that logs the email, in the deal when it can only be one. No model reads it."""
    people = _people(client, mail)
    person = _only_person(people)
    about = {"Id": person["AccountId"], "Name": person["Name"]}
    if mail.route == "call_to_crm" and len(deals := _deals(client, people)) == 1:
        about = deals[0]
    text = newest(mail.text) or "(no text)"
    if mail.text_cut or len(text) > MOST_LOGGED:
        text = f"{text[:MOST_LOGGED]}\n(cut, the email is longer)"
    values = {
        "Status": "Completed",
        "TaskSubtype": "Email",
        "ActivityDate": f"{mail.received_at.astimezone(UTC):%Y-%m-%d}",
        "WhoId": person["Id"],
        "WhatId": about["Id"],
    }
    return _new("Task", mail, person, about["Name"], text, values, "An email to log", "email")


def propose_case(client: SalesforceClient, model: Model, mail: Mail) -> Proposal:
    """A new case when the email asks for support. Its topic and priority are for Case Triage."""
    person = _only_person(_people(client, mail))
    text = newest(mail.text)
    whole = f"Subject: {mail.subject}\n\n{text}"
    if kind := sensitive(whole):
        raise NeedsPerson(f"It can be about something {kind}")
    if mail.text_cut or len(text) > call_notes.MOST_TEXT:
        raise NeedsPerson("It is too long to read")
    prompt = load("support_email")
    try:
        [call] = model.ask("support_email", prompt, f"<email>\n{whole}\n</email>", [REQUEST])
        if call.name != REQUEST["name"]:
            raise ModelError("The model did not answer in the expected form")
        answer = Request.model_validate(call.input)
    except (ModelError, ValidationError, ValueError):
        raise NeedsPerson("It could not be read") from None
    if not answer.asks:
        raise NeedsPerson("It does not ask for support")
    if call_notes.plain(answer.quote) not in call_notes.plain(whole):
        raise NeedsPerson("It is not clear what it asks for")
    values = {"Origin": "Email", "ContactId": person["Id"], "AccountId": person["AccountId"]}
    reason = f"It asks for support: “{answer.quote.strip()}”"
    proposal = _new("Case", mail, person, person["Name"], text, values, reason, prompt.id)
    if twin := _twin(_recent(client, proposal), proposal):
        raise NeedsPerson(f"There is already a case with this subject: {twin['CaseNumber']}")
    return proposal


def save(client: SalesforceClient, proposal: Proposal) -> tuple[str, str]:
    """Add an approved record, once, and read it back. An error that may pass is raised."""
    table, values = proposal["record"]["table"], proposal["record"]["values"]
    if set(values) != set(RECORDS.get(table, ())):
        raise ValueError(f"Not a record that can be added: {table} with {', '.join(values)}")
    try:
        if not (saved := _saved(client, proposal)):  # a previous try can have got this far
            people = crm.find_contacts(client, proposal["record"]["sender"])
            who = values["WhoId" if table == "Task" else "ContactId"]
            if who not in {person["Id"] for person in people}:
                return "failed", "The contact changed in Salesforce after this was proposed"
            if table == "Case" and (twin := _twin(_recent(client, proposal), proposal)):
                return "failed", f"There is already a case with this subject: {twin['CaseNumber']}"
            client.create(table, values)
            saved = _saved(client, proposal)
    except SalesforceError as error:
        if error.status in (400, 403, 404):
            return "failed", f"Salesforce refused: {error}"
        raise
    if not saved:  # trying again could leave two
        return "failed", "Salesforce accepted it, but it is not there. Look before asking again"
    other = [name for name in values if _plain(saved[name]) != _plain(values[name])]
    return "applied", f"Salesforce saved something else in {', '.join(other)}" if other else ""


def _new(
    table: str,
    mail: Mail,
    person: dict,
    about: str,
    text: str,
    values: dict[str, str],
    reason: str,
    source: str,
) -> Proposal:
    # The same email proposes the same id, and another one than the change in the deal.
    proposal_id = hashlib.sha256(f"{table} {mail.id}".encode()).hexdigest()[:32]
    if mail.attachments:
        text += f"\n\nAttachments: {', '.join(file.name for file in mail.attachments[:5])}"
    return {
        "id": proposal_id,
        "opportunity_id": person["Id"],
        "opportunity": about,
        "account": person["Account"],
        "changes": [],
        "reason": f"{reason}. From {person['Name']}",
        "requested_by": mail.sender,
        "source": source,
        "record": {
            "table": table,
            "values": {
                "Subject": " ".join(mail.subject.split())[:255] or "(no subject)",
                "Description": f"{text}\n\n{_mark(proposal_id)}",
                **values,
            },
            "sender": mail.sender,
            "since": mail.received_at.isoformat(),
        },
    }


def _mark(proposal_id: str) -> str:
    """To know a record again. It only counts at the very end, where no text of an email can be."""
    return f"Email {proposal_id}"


def _saved(client: SalesforceClient, proposal: Proposal) -> dict | None:
    mark = _mark(proposal["id"])
    found = _recent(client, proposal)
    return next((one for one in found if (one["Description"] or "").rstrip().endswith(mark)), None)


def _twin(found: list[dict], proposal: Proposal) -> dict | None:
    """A case about the same: an answer in its conversation, or one that Email-to-Case opened."""
    subject = _topic(proposal["record"]["values"]["Subject"])
    return next((one for one in found if _topic(one["Subject"]) == subject), None)


def _topic(subject: str | None) -> str:
    return _ANSWER.sub("", _plain(subject)).casefold()


_ANSWER = re.compile(r"^(?:(?:re|rv|fwd?|fw|reenv)\s*:\s*)+", re.I)


def _recent(client: SalesforceClient, proposal: Proposal) -> list[dict]:
    record = proposal["record"]
    table, values = record["table"], record["values"]
    who = values["WhoId" if table == "Task" else "ContactId"]
    # The clocks of the mailbox and of Salesforce are not the same one. A case can be older.
    before = timedelta(days=30) if table == "Case" else timedelta(hours=1)
    since = datetime.fromisoformat(record["since"]) - before
    fields = RECORDS[table] + (("CaseNumber",) if table == "Case" else ())
    return crm.list_of_contact(client, table, who, since, fields)


def _plain(value: str | None) -> str:
    return " ".join((value or "").split())


def _people(client: SalesforceClient, mail: Mail) -> list[dict]:
    """The contacts of the sender, all of one account. Nothing reads the email before this."""
    if mail.route == PERSON or not mail.verified:
        raise NeedsPerson(mail.reason or "The sender could not be verified. Do not reply to it")
    if mail.route not in ROUTES:
        raise NeedsPerson(f"Nothing here takes the emails of the route {mail.route[:40]}")
    people = [one for one in crm.find_contacts(client, mail.sender) if one["AccountId"]]
    accounts = {person["AccountId"] for person in people}
    if len(accounts) != 1:
        found = f"{len(accounts)} accounts have" if accounts else "No account has"
        raise NeedsPerson(f"{found} a contact with this address")
    return people


def _only_person(people: list[dict]) -> dict:
    if len(people) != 1:
        raise NeedsPerson(f"{people[0]['Account']} has {len(people)} contacts with this address")
    return people[0]


def _deals(client: SalesforceClient, people: list[dict]) -> list[dict]:
    return crm.list_opportunities(client, account_id=people[0]["AccountId"])


def _only_deal(person: dict, deals: list[dict]) -> dict:
    if len(deals) != 1:
        names = ", ".join(deal["Name"] for deal in deals[:5])
        raise NeedsPerson(
            f"The account has {len(deals)} open deals: {names}"
            if deals
            else f"{person['Account']} has no open deal"
        )
    return deals[0]


_ON_TOP = re.compile(
    r"^(?:on .{5,200} wrote:|el .{5,200} escribió:"
    r"|-{2,} ?(?:original message|forwarded message|mensaje original|mensaje reenviado) ?-{2,}"
    r"|_{20,}|(?:from|de): .+\n(?:(?:sent|date|to|subject|cc|enviado(?: el)?|fecha|para|asunto)"
    r": .*\n?)+)",
    re.I | re.M | re.S,
)


def newest(text: str) -> str:
    """Without the messages that it answers. Those can be ours, and a price we offered is not
    one that the customer accepted."""
    text = text.replace("\r\n", "\n")
    if found := _ON_TOP.search(text):
        text = text[: found.start()]
    return "\n".join(line for line in text.split("\n") if not line.startswith(">")).strip()
