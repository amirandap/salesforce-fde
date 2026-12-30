"""Renewal Radar: contracts that end soon, and what puts each one at risk."""

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TypedDict

from . import crm
from .client import SalesforceClient


@dataclass(frozen=True)
class Rules:
    days_ahead: int = 90
    idle_days: int = 30

    def __post_init__(self) -> None:
        if self.days_ahead < 1 or self.idle_days < 1:
            raise ValueError("days_ahead and idle_days must be 1 or more")


class Report(TypedDict):
    date: str
    ending: int
    at_risk: int
    contracts: list[dict]


def review(
    client: SalesforceClient,
    rules: Rules | None = None,
    owner: str | None = None,
    today: date | None = None,
) -> Report:
    """Check every contract that ends in the period. The ones that end first come first."""
    rules = rules or Rules()
    today = today or crm.date.today()
    until = today + timedelta(days=rules.days_ahead)
    contracts = crm.list_ending_contracts(client, today, until, owner=owner)
    deals = cases = Counter()
    if contracts:
        deals = Counter(crm.accounts_with_open_deals(client, today, until))
        cases = Counter(crm.accounts_with_urgent_cases(client, today, until))
    at_risk = []
    for contract in contracts:
        account = contract["AccountId"]
        problems = check(contract, deals[account], cases[account], rules, today)
        if problems:
            at_risk.append({**contract, "Problems": problems})
    return {
        "date": today.isoformat(),
        "ending": len(contracts),
        "at_risk": len(at_risk),
        "contracts": at_risk,
    }


def check(contract: dict, open_deals: int, urgent_cases: int, rules: Rules, today: date) -> list:
    """What puts one renewal at risk, in words the owner can act on."""
    problems = []
    if not open_deals:
        problems.append("No open deal on the account")
    last = contract["AccountLastActivityDate"]
    if not last:
        problems.append("No activity on the account")
    elif (idle := (today - date.fromisoformat(last)).days) > rules.idle_days:
        problems.append(f"No activity on the account for {idle} days")
    if urgent_cases:
        cases = "case" if urgent_cases == 1 else "cases"
        problems.append(f"{urgent_cases} open {cases} with high priority")
    return problems


def summary(report: Report, days_ahead: int, most: int = 10) -> str:
    """The report as plain text, short enough to read in a chat."""
    opening = f"Renewals on {report['date']}: "
    period = "by tomorrow" if days_ahead == 1 else f"in the next {days_ahead} days"
    if not report["ending"]:
        return f"{opening}no contract ends {period}."
    if not report["contracts"]:
        return f"{opening}{report['ending']} end {period}, none at risk."
    lines = [f"{opening}{report['at_risk']} of {report['ending']} that end {period} are at risk."]
    today = date.fromisoformat(report["date"])
    for contract in report["contracts"][:most]:
        left = (date.fromisoformat(contract["EndDate"]) - today).days
        when = {0: "ends today", 1: "ends tomorrow"}.get(left, f"ends in {left} days")
        number, owner = contract["ContractNumber"], contract["Owner"]
        lines.append(f"\n{contract['Account']} (contract {number}, {when}, {owner})")
        lines += [f"  - {problem}" for problem in contract["Problems"]]
    if report["at_risk"] > most:
        lines.append(f"\nAnd {report['at_risk'] - most} more.")
    return "\n".join(lines)
