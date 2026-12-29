"""Meeting Brief: what to know about an account before talking to it."""

from datetime import date
from typing import TypedDict

from . import crm, pipeline
from .client import SalesforceClient


class Brief(TypedDict):
    account: dict
    contacts: list[dict]
    deals: list[dict]
    tasks: list[dict]


def prepare(
    client: SalesforceClient,
    account_id: str,
    rules: pipeline.Rules | None = None,
    today: date | None = None,
) -> Brief:
    rules = rules or pipeline.Rules()
    today = today or crm.date.today()
    deals = crm.list_opportunities(client, account_id=account_id, limit=crm.MAX_ROWS)
    return {
        "account": crm.get_account(client, account_id),
        "contacts": crm.list_contacts(client, account_id),
        "deals": [{**deal, "Problems": pipeline.check(deal, rules, today)} for deal in deals],
        "tasks": crm.list_open_tasks(client, account_id),
    }
