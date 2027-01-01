"""An email of a customer to a proposed update, or to a person with the reason.

The email arrives already checked: who sent it, which mailbox, once. Here it is matched with one
contact, one account and one open deal. When any of them is in doubt nobody guesses.
"""

import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from . import call_notes, crm
from .call_notes import EMAIL
from .changes import Proposal
from .client import SalesforceClient
from .llm import Model, ModelError

PERSON = "person"


class Attachment(BaseModel):
    name: str


class Mail(BaseModel):
    """What this project uses of the message that the intake of email leaves in the queue."""

    model_config = ConfigDict(frozen=True, populate_by_name=True)

    id: Annotated[str, Field(pattern=r"^[0-9a-f]{32,64}$")]
    route: str
    reason: str | None = None
    sender: str = Field(alias="from", max_length=320)
    verified: bool
    subject: str
    text: str
    text_cut: bool = False
    attachments: list[Attachment] = []


class NeedsPerson(Exception):
    """Says why, in words for the channel."""


def propose(client: SalesforceClient, model: Model, mail: Mail) -> Proposal:
    """Nothing is written. Raises NeedsPerson when there is no single clear change."""
    if mail.route == PERSON or not mail.verified:
        raise NeedsPerson(mail.reason or "The sender could not be verified. Do not reply to it")
    deal = _deal(client, mail.sender)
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


def _deal(client: SalesforceClient, sender: str) -> dict:
    people = crm.find_contacts(client, sender)
    accounts = {person["AccountId"] for person in people if person["AccountId"]}
    if len(accounts) != 1:
        found = f"{len(accounts)} accounts have" if accounts else "No account has"
        raise NeedsPerson(f"{found} a contact with this address")
    deals = crm.list_opportunities(client, account_id=accounts.pop())
    if len(deals) != 1:
        names = ", ".join(deal["Name"] for deal in deals[:5])
        raise NeedsPerson(
            f"The account has {len(deals)} open deals: {names}"
            if deals
            else f"{people[0]['Account']} has no open deal"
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
