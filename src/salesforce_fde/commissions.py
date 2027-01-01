"""What each salesperson earned with the deals of a month, and what each customer gets back for the
orders of a quarter. It only calculates: it writes nothing and pays nobody.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from . import crm
from .client import SalesforceClient

EVERYONE = "everyone"
CENT = Decimal("0.01")


@dataclass(frozen=True)
class Rules:
    rates: tuple[str, ...] = ()  # "Dana Ruiz = 5", and "Everyone = 3" for the others
    rebates: tuple[str, ...] = ()  # "Northwind Freight = 50000: 2, 100000: 3.5"


def last_month(today: date) -> tuple[date, date]:
    end = today.replace(day=1) - timedelta(days=1)
    return end.replace(day=1), end


def last_quarter(today: date) -> tuple[date, date] | None:
    """Only in the month after one ends."""
    if today.month not in (1, 4, 7, 10):
        return None
    end = today.replace(day=1) - timedelta(days=1)
    return end.replace(month=end.month - 2, day=1), end


def read_rates(lines: tuple[str, ...]) -> dict[str, Decimal]:
    rates = {}
    for line in lines:
        name, _, percent = line.rpartition("=")
        rates[_key(name)] = _percent(percent)
    return rates


def read_rebates(lines: tuple[str, ...]) -> dict[str, list[tuple[Decimal, Decimal]]]:
    """For each customer, from how much and what percent. The highest one reached applies to
    everything they bought."""
    found = {}
    for line in lines:
        name, _, steps = line.rpartition("=")
        pairs = (step.split(":") for step in steps.split(","))
        levels = sorted((_number(start), _percent(percent)) for start, percent in pairs)
        found[_key(name)] = levels
    return found


def report(
    client: SalesforceClient, rules: Rules, today: date, held: frozenset[str] = frozenset()
) -> str:
    """`held` are the deals that Stripe does not bill as they were sold."""
    start, end = last_month(today)
    lines = [f"Commissions of {start:%B %Y}", *_commissions(client, rules, start, end, held)]
    if rules.rebates and (quarter := last_quarter(today)):
        lines += ["", f"Given back for the orders from {quarter[0]} to {quarter[1]}"]
        lines += _rebates(client, rules, *quarter)
    return "\n".join(lines)


def _commissions(
    client: SalesforceClient, rules: Rules, start: date, end: date, held: frozenset[str]
) -> list[str]:
    rates, people = read_rates(rules.rates), defaultdict(list)
    for deal in crm.list_won_deals(client, start):
        if deal["CloseDate"] <= end.isoformat():
            people[deal["Owner"]].append(deal)
    if not people:
        return ["No deal was won"]
    lines = []
    for owner in sorted(people):
        rate = rates.get(_key(owner), rates.get(EVERYONE))
        if rate is None:
            lines += ["", f"{owner}: has no rate in the settings, {_count(people[owner])} left out"]
            continue
        total, detail = Decimal(0), []
        for deal in people[owner]:
            about = f"  - {deal['Name']}, {deal['CloseDate']}"
            if deal["Amount"] is None:
                detail.append(f"{about}: has no amount, not counted")
                continue
            part = _part(Decimal(str(deal["Amount"])), rate)
            if deal["Id"] in held:
                detail.append(f"{about}: {part:,} waits until Stripe bills it as it was sold")
                continue
            total += part
            detail.append(f"{about}: {rate:f}% of {Decimal(str(deal['Amount'])):,} is {part:,}")
        lines += ["", f"{owner}: {total:,}", *detail]
    return lines


def _rebates(client: SalesforceClient, rules: Rules, start: date, end: date) -> list[str]:
    levels, bought = read_rebates(rules.rebates), defaultdict(Decimal)
    names = {}
    for order in crm.list_orders(client, start, end):
        key = _key(order["Account"] or "")
        names[key] = order["Account"]
        bought[key] += Decimal(str(order["TotalAmount"] or 0))
    lines = []
    for key, steps in levels.items():
        if key not in bought:
            lines.append(f"  - {key}: no orders. Check that the name is the one in Salesforce")
            continue
        total = bought[key]
        reached = [percent for from_, percent in steps if total >= from_]
        if reached:
            said = f"{reached[-1]:f}% is {_part(total, reached[-1]):,}"
        else:
            said = f"nothing, the first level is {steps[0][0]:,}"
        lines.append(f"  - {names[key]}: bought {total:,}, {said}")
    return lines


def _part(amount: Decimal, percent: Decimal) -> Decimal:
    return (amount * percent / 100).quantize(CENT, ROUND_HALF_UP)


def _count(deals: list[dict]) -> str:
    return "1 deal" if len(deals) == 1 else f"{len(deals)} deals"


def _key(name: str) -> str:
    return " ".join(name.split()).casefold()


def _number(text: str) -> Decimal:
    return Decimal(text.strip())


def _percent(text: str) -> Decimal:
    return Decimal(text.strip().removesuffix("%").strip())
