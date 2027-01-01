"""Order Watch: customers that stop buying, that buy less, and what is time to order again.

Each customer is compared with their own rhythm. Thirty days of silence is an alarm for one who buys
every week and nothing for one who buys each quarter.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from typing import TypedDict

from . import crm
from .client import SalesforceClient

LOOK_BACK = 365
FEWEST = 4  # days with an order before a customer has a rhythm
FEWEST_OF_A_PRODUCT = 3
AHEAD = 7  # the report comes once a week


@dataclass(frozen=True)
class Rules:
    times_late: int = 2  # silence, in times of the usual gap
    quiet_days: int = 21  # and never less than this
    drop_percent: int = 40
    period_days: int = 90
    smallest: int = 1000  # what a period has to be worth for its drop to matter


class Report(TypedDict):
    date: str
    customers: int  # with a rhythm
    quiet: list[dict]
    less: list[dict]
    due: list[dict]


def review(client: SalesforceClient, rules: Rules, today: date) -> Report:
    since = today - timedelta(days=LOOK_BACK)
    customers = defaultdict(list)
    for order in crm.list_orders(client, since, today):
        customers[order["AccountId"]].append(order)
    regular = {
        account: orders for account, orders in customers.items() if len(_days(orders)) >= FEWEST
    }
    quiet, less = [], []
    for orders in regular.values():
        if late := _quiet(orders, rules, today):
            quiet.append(late)
        elif drop := _less(orders, rules, today):
            less.append(drop)
    silent = {one["AccountId"] for one in quiet}
    products = defaultdict(list)
    for line in crm.list_ordered_products(client, since, today) if regular else []:
        if line["OrderAccountId"] in regular.keys() - silent:
            products[line["OrderAccountId"], line["Product2"]].append(line)
    due = [_due(lines, customers[key[0]][-1], today) for key, lines in products.items()]
    return {
        "date": today.isoformat(),
        "customers": len(regular),
        "quiet": sorted(quiet, key=lambda one: -one["Bought"]),
        "less": sorted(less, key=lambda one: one["Now"] - one["Before"]),
        "due": sorted(filter(None, due), key=lambda one: one["Next"]),
    }


def _quiet(orders: list[dict], rules: Rules, today: date) -> dict | None:
    days = _days(orders)
    gap, silence = _gap(days), (today - days[-1]).days
    if silence <= max(rules.quiet_days, rules.times_late * gap):
        return None
    bought = round(sum(order["TotalAmount"] or 0 for order in orders))
    return _who(orders[-1]) | {"Gap": gap, "Silence": silence, "Bought": bought}


def _less(orders: list[dict], rules: Rules, today: date) -> dict | None:
    """The last period against the one before it, both with the same days."""
    middle = today - timedelta(days=rules.period_days)
    start = middle - timedelta(days=rules.period_days)
    now = before = 0.0
    for order in orders:
        day = date.fromisoformat(order["EffectiveDate"])
        if day > middle:
            now += order["TotalAmount"] or 0
        elif day > start:
            before += order["TotalAmount"] or 0
    if before < rules.smallest or now > before * (1 - rules.drop_percent / 100):
        return None
    return _who(orders[-1]) | {"Now": round(now), "Before": round(before)}


def _due(lines: list[dict], order: dict, today: date) -> dict | None:
    """Only what they buy at regular times, when the next one is this week or just went by."""
    sold = defaultdict(float)
    for line in lines:
        sold[date.fromisoformat(line["OrderEffectiveDate"])] += line["Quantity"]
    days = sorted(sold)
    if len(days) < FEWEST_OF_A_PRODUCT:
        return None
    gaps = [(after - day).days for day, after in zip(days, days[1:], strict=False)]
    gap = round(median(gaps))
    if gap < AHEAD or max(gaps) > 1.5 * gap or min(gaps) < gap / 2:
        return None
    following = days[-1] + timedelta(days=gap)
    if not today - timedelta(days=gap // 2) <= following <= today + timedelta(days=AHEAD):
        return None
    return _who(order) | {
        "Product": lines[0]["Product2"],
        "Quantity": median(sold.values()),
        "Gap": gap,
        "Last": days[-1].isoformat(),
        "Next": following.isoformat(),
    }


def _days(orders: list[dict]) -> list[date]:
    return sorted({date.fromisoformat(order["EffectiveDate"]) for order in orders})


def _gap(days: list[date]) -> int:
    return round(median((after - day).days for day, after in zip(days, days[1:], strict=False)))


def _who(order: dict) -> dict:
    return {name: order[name] for name in ("AccountId", "Account", "Owner")}


def summary(report: Report, rules: Rules, most: int = 10) -> str:
    """The messages for the customer are written from the numbers. A person sends them."""
    opening = f"Orders on {report['date']}: "
    if not report["customers"]:
        return f"{opening}no customer has enough orders to know their rhythm."
    counts = f"{len(report['quiet'])} stopped buying, {len(report['less'])} buy less"
    lines = [f"{opening}{report['customers']} regular customers, {counts}."]

    def add(title: str, rows: list[dict], write) -> None:
        if rows:
            lines.append(f"\n{title}")
            lines.extend(f"  - {write(row)}" for row in rows[:most])
        if len(rows) > most:
            lines.append(f"  And {len(rows) - most} more")

    add(
        "Stopped buying",
        report["quiet"],
        lambda one: (
            f"{one['Account']} ({one['Owner']}): bought every {one['Gap']} days, nothing for "
            f"{one['Silence']}. {one['Bought']:,} in the last year"
        ),
    )
    add(
        f"Buy less than in the {rules.period_days} days before",
        report["less"],
        lambda one: (
            f"{one['Account']} ({one['Owner']}): from {one['Before']:,} to {one['Now']:,}, "
            f"{round(100 * (1 - one['Now'] / one['Before']))}% less"
        ),
    )
    add("Time to order again, with a message to send", report["due"], _message)
    return "\n".join(lines)


def _message(one: dict) -> str:
    last = date.fromisoformat(one["Last"])
    asks = (
        f"Hello, your last order of {one['Product']} was on {last:%B} {last.day} and you usually "
        f"order {one['Quantity']:g} every {one['Gap']} days. Shall we prepare the same again?"
    )
    return f"{one['Account']} ({one['Owner']}), around {one['Next']}: “{asks}”"
