"""Signed deals against what Stripe bills for them. It only reads, on both sides.

A subscription says which deal it belongs to with the Salesforce id in `metadata.opportunity_id`.
What cannot be compared for sure is reported as that, never guessed.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import httpx

from . import crm, telemetry
from .client import SalesforceClient
from .config import ConfigError

MOST = 20  # gaps in one message, the next ones wait for the next day
STRIPE_VERSION = "2026-12-16.endive"  # an account can be set to any, this one fixes the fields
_LIVE = {"active", "trialing", "past_due"}
_PER_YEAR = {"month": 12, "year": 1}
# Stripe writes 500 yen as 500 and 5 dinars as 5000.
_NO_DECIMALS = set("bif clp djf gnf jpy kmf krw mga pyg rwf vnd vuv xaf xof xpf".split())
_THREE_DECIMALS = set("bhd jod kwd omr tnd".split())


class StripeError(Exception):
    pass


@dataclass(frozen=True)
class Subscription:
    id: str
    deal_id: str
    yearly: Decimal | None  # None when it depends on something that is not in the subscription
    currency: str
    status: str
    discounted: bool = False


@dataclass(frozen=True)
class Rules:
    currency: str = "USD"
    tolerance_percent: int = 1
    grace_days: int = 7
    look_back_days: int = 365


@dataclass(frozen=True)
class Gap:
    deal: dict
    what: str

    @property
    def key(self) -> str:
        return f"billing {self.deal['Id']}"


class Stripe:
    """Accepts only a restricted key. A secret one could also charge and refund."""

    def __init__(self, key: str, http: httpx.Client):
        self._key = key
        self._http = http

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Stripe":
        if not (key := env.get("STRIPE_KEY", "")).startswith("rk_"):
            raise ConfigError("STRIPE_KEY must be a restricted key that can only read, rk_...")
        return cls(key, httpx.Client(timeout=20))

    def subscriptions(self) -> list[Subscription]:
        found: list[Subscription] = []
        params: dict = {"status": "all", "limit": 100}
        while True:
            page = self._get(params)
            found += [_subscription(row) for row in page["data"]]
            if not page["has_more"]:
                return found
            params["starting_after"] = page["data"][-1]["id"]

    def _get(self, params: dict) -> dict:
        try:
            with telemetry.timed("stripe"):
                response = self._http.get(
                    "https://api.stripe.com/v1/subscriptions",
                    params=params,
                    headers={
                        "Authorization": f"Bearer {self._key}",
                        "Stripe-Version": STRIPE_VERSION,
                    },
                )
        except httpx.HTTPError as error:
            raise StripeError(type(error).__name__) from error
        if response.status_code != 200:
            raise StripeError(f"HTTP {response.status_code}")  # its text can quote the key
        return response.json()


def find_gaps(
    client: SalesforceClient, billed: list[Subscription], rules: Rules, today: date
) -> list[Gap]:
    """Every won deal that is not billed as it was sold, the oldest first."""
    since = today - timedelta(days=rules.look_back_days)
    by_deal: dict[str, list[Subscription]] = {}
    for one in billed:
        by_deal.setdefault(_same(one.deal_id), []).append(one)
    deals = crm.list_won_deals(client, since)
    return [
        Gap(deal, what)
        for deal in deals
        if (what := check(deal, by_deal.get(_same(deal["Id"]), []), rules, today))
    ]


def check(deal: dict, mine: list[Subscription], rules: Rules, today: date) -> str | None:
    """What is wrong with the billing of one deal. The amount of the deal is for a year."""
    live = [one for one in mine if one.status in _LIVE]
    if not live:
        if (today - date.fromisoformat(deal["CloseDate"])).days <= rules.grace_days:
            return None
        return f"its subscription is {mine[0].status}" if mine else "nobody is billing it"
    if deal["Amount"] is None:
        return "it is billed, but the deal has no amount"
    currencies = sorted({one.currency for one in live})
    if currencies != [rules.currency]:
        return f"it is billed in {' and '.join(currencies)}, not {rules.currency}"
    if any(one.yearly is None for one in live):
        return "its price depends on usage or tiers, compare it by hand"
    if any(one.discounted for one in live):
        return "it has a discount in Stripe, check that it was part of the deal"
    sold, yearly = Decimal(str(deal["Amount"])), sum(one.yearly for one in live)
    if abs(yearly - sold) * 100 <= sold * rules.tolerance_percent:
        return None
    return f"sold at {sold:,.2f} {rules.currency} a year, billed at {yearly:,.2f}"


def message(gaps: list[Gap], more: int = 0) -> str:
    """Plain text. `more` are the ones that did not fit today."""
    count = len(gaps) + more
    deals = "deal does" if count == 1 else "deals do"
    lines = [f"{count} signed {deals} not match what Stripe bills:"]
    for gap in gaps:
        deal = gap.deal
        lines.append(
            f"\n{deal['Name']} ({deal['Account'] or 'no account'}, {deal['Owner']}, "
            f"closed {deal['CloseDate']})\n  - {gap.what}"
        )
    if more:
        lines.append(f"\nAnd {more} more, in the message of the next day.")
    return "\n".join(lines)


def _subscription(row: dict) -> Subscription:
    items = row["items"]["data"]
    amounts = [_yearly(item) for item in items]
    clear = None not in amounts and not row["items"].get("has_more")
    return Subscription(
        id=row["id"],
        deal_id=(row.get("metadata") or {}).get("opportunity_id") or "",
        yearly=_in_units(sum(amounts, Decimal(0)), row["currency"]) if clear else None,
        currency=row["currency"].upper(),
        status=row["status"],
        discounted=any(one.get("discount") or one.get("discounts") for one in (row, *items)),
    )


def _yearly(item: dict) -> Decimal | None:
    price, quantity = item["price"], item.get("quantity")
    recurring = price.get("recurring") or {}
    times = _PER_YEAR.get(recurring.get("interval"))
    amount = price.get("unit_amount")
    if not times or type(amount) is not int or type(quantity) is not int:
        return None
    if price.get("transform_quantity"):
        return None
    return Decimal(amount * quantity * times) / recurring["interval_count"]


def _in_units(amount: Decimal, currency: str) -> Decimal:
    decimals = 0 if currency in _NO_DECIMALS else 3 if currency in _THREE_DECIMALS else 2
    return round(amount / 10**decimals, 2)


def _same(record_id: str) -> str:
    """Salesforce writes the same id with 15 or 18 characters."""
    return record_id[:15]
