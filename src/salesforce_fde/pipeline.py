"""Pipeline Watch: open deals that need attention, and why."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import TypedDict

from . import crm
from .client import SalesforceClient
from .config import ConfigError


@dataclass(frozen=True)
class Rules:
    idle_days: int = 14
    closing_days: int = 30

    def __post_init__(self) -> None:
        if self.idle_days < 1 or self.closing_days < 1:
            raise ValueError("idle_days and closing_days must be 1 or more")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Rules":
        try:
            return cls(
                idle_days=int(env.get("WATCH_IDLE_DAYS") or cls.idle_days),
                closing_days=int(env.get("WATCH_CLOSING_DAYS") or cls.closing_days),
            )
        except ValueError as error:
            raise ConfigError(f"WATCH_IDLE_DAYS and WATCH_CLOSING_DAYS: {error}") from error


class Report(TypedDict):
    date: str
    open_deals: int
    flagged_deals: int
    flagged_amount: float
    deals: list[dict]


def review(
    client: SalesforceClient,
    rules: Rules | None = None,
    owner: str | None = None,
    today: date | None = None,
) -> Report:
    """Check every open deal. The biggest amounts come first."""
    rules = rules or Rules()
    today = today or crm.date.today()
    deals = crm.list_opportunities(client, owner=owner, limit=None)
    flagged = [
        {**deal, "Problems": problems} for deal in deals if (problems := check(deal, rules, today))
    ]
    flagged.sort(key=lambda deal: -(deal["Amount"] or 0))
    return {
        "date": today.isoformat(),
        "open_deals": len(deals),
        "flagged_deals": len(flagged),
        "flagged_amount": sum(deal["Amount"] or 0 for deal in flagged),
        "deals": flagged,
    }


def check(deal: dict, rules: Rules, today: date) -> list[str]:
    """What is wrong with one deal, in words a salesperson can act on."""
    problems = []
    days_left = (date.fromisoformat(deal["CloseDate"]) - today).days
    if days_left < 0:
        problems.append(f"Close date passed {_days(-days_left)} ago")
    elif days_left <= rules.closing_days and not deal["NextStep"]:
        when = "today" if days_left == 0 else f"in {_days(days_left)}"
        problems.append(f"Closes {when} with no next step")
    if not deal["LastActivityDate"]:
        problems.append("No activity on record")
    else:
        idle = (today - date.fromisoformat(deal["LastActivityDate"])).days
        if idle > rules.idle_days:
            problems.append(f"No activity for {_days(idle)}")
    if deal["Amount"] is None:
        problems.append("No amount")
    return problems


def summary(report: Report, most: int = 10) -> str:
    """The report as plain text, short enough to read in a chat."""
    if not report["deals"]:
        return f"Pipeline on {report['date']}: {report['open_deals']} open, none need attention."
    lines = [
        f"Pipeline on {report['date']}: {report['flagged_deals']} of {report['open_deals']} "
        f"open deals need attention, {report['flagged_amount']:,.0f} in total."
    ]
    for deal in report["deals"][:most]:
        amount = "no amount" if deal["Amount"] is None else f"{deal['Amount']:,.0f}"
        lines.append(f"\n{deal['Name']} ({deal['Account']}, {amount}, {deal['Owner']})")
        lines += [f"  - {problem}" for problem in deal["Problems"]]
    hidden = report["flagged_deals"] - most
    if hidden > 0:
        lines.append(f"\nAnd {hidden} more.")
    return "\n".join(lines)


def _days(count: int) -> str:
    return "1 day" if count == 1 else f"{count} days"
