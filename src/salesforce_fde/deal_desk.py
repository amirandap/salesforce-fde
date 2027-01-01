"""The internal note of a deal: facts from Salesforce, each with its field, and a short opening.

The facts are written by this code. The model only writes the opening, and a figure in it that is
not among the facts stops everything. The note is saved after a person approves it.
"""

import hashlib
import json
import re
import uuid
from datetime import date
from typing import TypedDict

from pydantic import BaseModel, Field, ValidationError

from . import crm, pipeline
from .call_notes import amounts
from .changes import Proposal
from .client import SalesforceClient, SalesforceError
from .llm import Model, ModelError
from .prompts import load

# A figure in words would pass the check without being looked at.
_IN_WORDS = re.compile(
    r"\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|half|double|twice|triple)\b",
    re.I,
)


class Opening(BaseModel):
    opening: str = Field(min_length=1, max_length=900)
    questions: list[str] = Field(max_length=3)


class Facts(TypedDict):
    name: str
    account: str | None
    lines: list[str]
    risks: list[str]
    missing: list[str]
    amount: float | None
    discount: float | None  # percent
    seen: str  # what the deal was, to notice later that it changed


TOOL = {
    "name": "write_opening",
    "description": "Write the opening of the note.",
    "inputSchema": {"json": Opening.model_json_schema()},
}


def draft(
    client: SalesforceClient,
    model: Model,
    opportunity_id: str,
    requested_by: str,
    rules: pipeline.Rules | None = None,
) -> Proposal:
    """Nothing is written. The note still needs a person."""
    facts = gather(client, opportunity_id, rules)
    prompt = load("deal_note")
    known = _text(facts)
    calls = model.ask("deal_note", prompt, known, [TOOL])
    try:
        [call] = calls
        written = Opening.model_validate(call.input)
    except (ValueError, ValidationError):
        raise ModelError("The model did not answer in the expected form") from None
    said = " ".join([written.opening, *written.questions])
    if unknown := _unknown_figures(said, known):
        raise ValueError(f"The note said figures that are not in Salesforce: {', '.join(unknown)}")
    questions = ["", "To settle", *[f"- {one}" for one in written.questions]]
    body = [written.opening, *(questions if written.questions else []), "", known]
    return {
        "id": uuid.uuid4().hex,
        "opportunity_id": opportunity_id,
        "opportunity": facts["name"],
        "account": facts["account"],
        "changes": [],
        "reason": "Internal note of the deal",
        "requested_by": requested_by,
        "source": prompt.id,
        "amount": facts["amount"],
        "discount": facts["discount"],
        "note": {"body": "\n".join(body), "seen": facts["seen"]},
    }


def save(client: SalesforceClient, proposal: Proposal) -> tuple[str, str]:
    """Write an approved note, once. An error that may pass is raised, to be tried again."""
    title = f"Deal note {proposal['id'][:12]}"
    deal_id, note = proposal["opportunity_id"], proposal["note"]
    try:
        if crm.find_note(client, deal_id, title):  # a previous try got this far
            return "applied", ""
        if gather(client, deal_id)["seen"] != note["seen"]:
            return "failed", "The deal changed in Salesforce after this was written"
        client.create("Note", {"ParentId": deal_id, "Title": title, "Body": note["body"]})
    except SalesforceError as error:
        if error.status in (400, 403, 404):
            return "failed", f"Salesforce refused: {error}"
        raise
    except ValueError as problem:  # the deal is gone or closed
        return "failed", str(problem)
    return "applied", ""


def gather(
    client: SalesforceClient, opportunity_id: str, rules: pipeline.Rules | None = None
) -> Facts:
    deal = crm.get_opportunity(client, opportunity_id)
    if deal["IsClosed"]:
        raise ValueError(f"{deal['Name']} is closed")
    products = crm.list_products(client, opportunity_id)
    people = crm.list_deal_people(client, opportunity_id)
    contracts = crm.list_active_contracts(client, deal["AccountId"]) if deal["AccountId"] else []

    lines = [
        f"{label}: {_figure(deal[field])} (Opportunity.{field})"
        for label, field in _DEAL.items()
        if deal[field] not in (None, "")
    ]
    missing = [label for label, field in _DEAL.items() if deal[field] in (None, "")]
    for one in products:
        listed = f", list price {_figure(one['ListPrice'])}" if one["ListPrice"] else ""
        lines.append(
            f"Product: {one['Name']}, {_figure(one['Quantity'])} at "
            f"{_figure(one['UnitPrice'])}{listed} (OpportunityLineItem)"
        )
    discount = _discount(products)
    if discount is not None:
        lines.append(f"Discount: {_figure(discount)}% (OpportunityLineItem.ListPrice, TotalPrice)")
    for one in people:
        role = one["Role"] or "no role"
        title = f", {one['ContactTitle']}" if one["ContactTitle"] else ""
        lines.append(f"Person: {one['Contact']}{title}, {role} (OpportunityContactRole)")
    for one in contracts:
        lines.append(f"Contract: {one['StartDate']} to {one['EndDate']} (Contract)")
    missing += ["Products"] * (not products) + ["People of the deal"] * (not people)
    missing += ["Discount"] * (bool(products) and discount is None)
    missing += ["Contract with its term"] * (not contracts)
    # Activity comes and goes without changing the deal.
    same = [{k: v for k, v in deal.items() if k != "LastActivityDate"}, products, people, contracts]
    return {
        "name": deal["Name"],
        "account": deal["Account"],
        "lines": [f"Deal: {deal['Name']}", f"Account: {deal['Account'] or 'none'}", *lines],
        "risks": pipeline.check(deal, rules or pipeline.Rules(), crm.date.today()),
        "missing": missing,
        "amount": deal["Amount"],
        "discount": discount,
        "seen": hashlib.sha256(json.dumps(same, sort_keys=True).encode()).hexdigest(),
    }


_DEAL = {
    "Stage": "StageName",
    "Amount": "Amount",
    "Close date": "CloseDate",
    "Next step": "NextStep",
    "Owner": "Owner",
}


def _discount(products: list[dict]) -> float | None:
    """Over the list price of everything. Without all the list prices there is no figure."""
    if not products or any(not one["ListPrice"] or not one["Quantity"] for one in products):
        return None
    listed = sum(one["ListPrice"] * one["Quantity"] for one in products)
    return round(100 * (1 - sum(one["TotalPrice"] for one in products) / listed), 1)


def _text(facts: Facts) -> str:
    parts = {"Facts": facts["lines"], "Risks": facts["risks"], "Missing": facts["missing"]}
    return "\n\n".join(
        "\n".join([title, *[f"- {line}" for line in lines or ["None"]]])
        for title, lines in parts.items()
    )


def _unknown_figures(said: str, known: str) -> list[str]:
    figures = [f"{one:,.10g}" for one in sorted(amounts(said) - amounts(known))]
    return figures + sorted({word.lower() for word in _IN_WORDS.findall(said)})


def _figure(value: str | float | date) -> str:
    return f"{value:,.10g}" if isinstance(value, int | float) else str(value)
