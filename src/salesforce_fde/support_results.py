"""Whether the drafts of Case Triage help, in numbers that can be checked by hand.

It looks at the cases of one week, and waits another week before counting, so a case had time to be
opened again. It compares groups and never says that the draft caused the difference: a case gets
no draft when nothing that was answered before covers it, and those are often the harder ones.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median

from . import crm, telemetry
from .case_triage import proposal_id
from .client import SalesforceClient

WAIT_DAYS = 7
BACK_WITHIN = timedelta(hours=72)
# Not used: nobody decided in time, or the case had changed when it was going to be written.
APPROVED, REJECTED, NOT_USED, NONE = (
    "Draft approved",
    "Draft rejected",
    "Draft not used",
    "No draft",
)
GROUPS = (APPROVED, REJECTED, NOT_USED, NONE)
UNSORTED = "Not sorted"


@dataclass(frozen=True)
class Group:
    name: str
    cases: int
    answered: int  # how many have a first answer, which is what the median is made of
    first_answer_hours: float | None
    closed: int
    reopened: int | None  # None when Salesforce does not keep the history of the status
    came_back: int


@dataclass(frozen=True)
class Results:
    start: datetime
    end: datetime
    groups: list[Group]
    topics: list[Group]
    decided: dict[str, tuple[int, int]]  # drafts approved and rejected, by topic
    model_cost: float | None  # None when it is not recorded
    saved_at_most: float | None
    why_not: str = ""


@dataclass(frozen=True)
class Rules:
    case_cost: int | None = None  # dollars, what a case costs when a person does all of it
    minimum: int = 30  # cases in each of the two groups, to say anything about money


def period(today: datetime) -> tuple[datetime, datetime]:
    """Seven whole days that ended a week ago, in the time zone of `today`."""
    end = today.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=WAIT_DAYS)
    return end - timedelta(days=7), end


def measure(
    client: SalesforceClient,
    proposal: Callable[[str], dict],
    cost: float | None,
    rules: Rules,
    start: datetime,
    end: datetime,
) -> Results:
    """`proposal` finds what Case Triage proposed, and how it ended, by the id of the proposal."""
    cases = crm.list_cases(client, start, end)
    ids = [case["Id"] for case in cases]
    answers = crm.first_answers(client, ids)
    reopened = crm.reopened_cases(client, ids)
    people = sorted({case["ContactId"] for case in cases if case["ContactId"]})
    later = crm.cases_of_contacts(client, people, start)
    rows = []
    for case in cases:
        group, topic = _place(proposal(proposal_id(case["Id"])))
        rows.append(
            {
                "group": group,
                "topic": topic,
                "hours": _hours(case, answers),
                "closed": bool(case["ClosedDate"]) or case["Id"] in (reopened or ()),
                "reopened": None if reopened is None else case["Id"] in reopened,
                "back": _came_back(case, later),
            }
        )
    groups = [_count(name, [r for r in rows if r["group"] == name]) for name in GROUPS]
    topics = sorted({row["topic"] for row in rows}, key=lambda name: (name == UNSORTED, name))
    return Results(
        start,
        end,
        groups,
        [_count(name, [r for r in rows if r["topic"] == name]) for name in topics],
        {
            name: tuple(
                sum(r["topic"] == name and r["group"] == group for r in rows)
                for group in (APPROVED, REJECTED)
            )
            for name in topics
        },
        cost,
        *_saved(rows, groups, cost, rules),
    )


def summary(results: Results) -> str:
    """Plain text for a chat, with what the numbers cannot say."""
    last = results.end - timedelta(days=1)
    total = sum(group.cases for group in results.groups)
    opening = f"Support from {results.start:%Y-%m-%d} to {last:%Y-%m-%d}: {total} new cases."
    if not total:
        return opening
    lines = [opening]
    lines += [f"\n{group.name}: {_line(group)}" for group in results.groups if group.cases]
    lines.append("\nBy topic")
    for topic in results.topics:
        approved, rejected = results.decided[topic.name]
        lines.append(
            f"  - {topic.name}: {_line(topic)}. Drafts: {approved} approved, {rejected} rejected"
        )
    cost = results.model_cost
    lines.append("")
    lines.append("Model: cost not recorded." if cost is None else f"Model: ${cost:,.2f}.")
    if results.saved_at_most is None:
        lines.append(f"Savings: not shown, {results.why_not}.")
    else:
        lines.append(
            f"Savings: at most ${results.saved_at_most:,.0f}, if each approved draft that closed "
            "for good had replaced all the work of a person. The real figure is lower."
        )
    lines.append(
        "These groups are not alike: a case gets no draft when nothing answered before covers it. "
        "A better number for one of them does not prove that the draft made it better."
    )
    if any(group.reopened is None for group in results.groups):
        lines.append(
            "Salesforce has no history of the status of these cases, so the ones opened again are "
            "not counted. Turn on field history for it."
        )
    return "\n".join(lines)


def record(results: Results) -> None:
    """The same numbers for the dashboard."""
    for group in results.groups:
        numbers = {
            "cases": group.cases,
            "first_answer_hours": group.first_answer_hours,
            "closed": group.closed,
            "reopened": group.reopened,
            "came_back": group.came_back,
        }
        known = {name: value for name, value in numbers.items() if value is not None}
        telemetry.report("support_results", group.name, **known)


def _place(item: dict) -> tuple[str, str]:
    """The group and the topic of a case, from its proposal. Without one a person took it."""
    if not item:
        return NONE, UNSORTED
    topic = item["proposal"]["reason"].partition(": “")[0]
    if "Draft of a reply, not sent:" not in item["proposal"]["case"]["comment"]:
        return NONE, topic
    return {"applied": APPROVED, "rejected": REJECTED}.get(item["status"], NOT_USED), topic


def _hours(case: dict, answers: dict[str, datetime]) -> float | None:
    if not (first := answers.get(case["Id"])):
        return None
    return (first - crm.moment(case["CreatedDate"])).total_seconds() / 3600


def _came_back(case: dict, later: Iterable[dict]) -> bool:
    """The same contact opened another case soon after this one was closed."""
    if not case["ClosedDate"] or not case["ContactId"]:
        return False
    closed = crm.moment(case["ClosedDate"])
    return any(
        other["ContactId"] == case["ContactId"]
        and other["Id"] != case["Id"]
        and closed < crm.moment(other["CreatedDate"]) <= closed + BACK_WITHIN
        for other in later
    )


def _count(name: str, rows: list[dict]) -> Group:
    hours = [row["hours"] for row in rows if row["hours"] is not None]
    unknown = any(row["reopened"] is None for row in rows)
    return Group(
        name,
        len(rows),
        len(hours),
        round(median(hours), 1) if hours else None,
        sum(row["closed"] for row in rows),
        None if unknown else sum(row["reopened"] for row in rows),
        sum(row["back"] for row in rows),
    )


def _saved(
    rows: list[dict], groups: list[Group], cost: float | None, rules: Rules
) -> tuple[float | None, str]:
    count = {group.name: group.cases for group in groups}
    if rules.case_cost is None:
        return None, "nobody wrote what a case costs in the settings"
    if cost is None:
        return None, "the cost of the model is not recorded"
    if any(row["reopened"] is None for row in rows):
        return None, "nobody knows which cases were opened again"
    if min(count[APPROVED], count[NONE]) < rules.minimum:
        return None, (
            f"there are {count[APPROVED]} cases with an approved draft and {count[NONE]} without "
            f"one, and it takes {rules.minimum} of each"
        )
    good = sum(
        row["group"] == APPROVED and row["closed"] and not row["reopened"] and not row["back"]
        for row in rows
    )
    return max(0.0, good * rules.case_cost - cost), ""


def _line(group: Group) -> str:
    noun = "case" if group.cases == 1 else "cases"
    parts = [f"{group.cases} {noun}"]
    if group.first_answer_hours is None:
        parts.append("no first answer on record")
    else:
        parts.append(
            f"first answer in {group.first_answer_hours:g} hours "
            f"(median of {group.answered} answered)"
        )
    if group.reopened is not None:
        parts.append(f"{group.reopened} of {group.closed} closed were opened again")
    parts.append(f"{group.came_back} came back in 72 hours")
    return ", ".join(parts)
