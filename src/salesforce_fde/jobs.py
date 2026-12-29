"""Work nobody has to ask for. Each job arrives as one message from the queue.

`pipeline_summary` posts Pipeline Watch in the team channel. `find_meetings` looks for meetings
about to start and queues a `meeting_brief` for each one, so one that fails is retried alone.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import briefs, crm, pipeline
from .client import SalesforceClient
from .slack import Slack, clock, escape

MOST = 10  # of each kind in a message, it has to be read in the elevator


@dataclass(frozen=True)
class Jobs:
    salesforce: SalesforceClient
    slack: Slack
    channel: str
    enqueue: Callable[[dict, str], None]
    rules: pipeline.Rules = field(default_factory=pipeline.Rules)

    def run(self, message: dict) -> None:
        jobs = {
            "pipeline_summary": self.pipeline_summary,
            "find_meetings": self.find_meetings,
            "meeting_brief": self.meeting_brief,
        }
        arguments = dict(message)
        name = arguments.pop("job", None)
        if name not in jobs:
            raise ValueError(f"Unknown job: {name}")
        jobs[name](**arguments)

    def pipeline_summary(self, scheduled_at: str) -> None:
        report = pipeline.review(self.salesforce, self.rules)
        self.slack.post(self.channel, escape(pipeline.summary(report)))

    def find_meetings(self, scheduled_at: str, minutes_ahead: int, every_minutes: int) -> None:
        # Counted from the scheduled time, so a late or repeated run sees the same meetings
        # and consecutive runs leave no gap between them.
        start = datetime.fromisoformat(scheduled_at) + timedelta(minutes=minutes_ahead)
        end = start + timedelta(minutes=every_minutes)
        for meeting in crm.list_meetings(self.salesforce, start, end, limit=None):
            self.enqueue({"job": "meeting_brief", "event_id": meeting["Id"]}, meeting["Id"])

    def meeting_brief(self, event_id: str) -> None:
        meeting = crm.find_meeting(self.salesforce, event_id)
        if not meeting:  # cancelled since it was found
            return
        brief = briefs.prepare(self.salesforce, meeting["AccountId"], self.rules)
        email = meeting.get("OwnerEmail")
        person = self.slack.user_id(email) if email else None
        text = brief_text(meeting, brief)
        if not person:
            text = f"For {escape(meeting['Owner'] or 'nobody assigned')}\n{text}"
        self.slack.post(person or self.channel, text)


def brief_text(meeting: dict, brief: briefs.Brief) -> str:
    account = brief["account"]
    start = datetime.fromisoformat(meeting["StartDateTime"])
    about = [account["Industry"], account["Type"]]
    last = account["LastActivityDate"]
    about.append(f"last activity {last}" if last else "no activity on record")
    lines = [
        f"*{escape(account['Name'])}* at {clock(start)}: {_words(meeting['Subject'])}",
        _words(*about),
    ]
    lines += _section(
        "People", [_words(person["Name"], person["Title"]) for person in brief["contacts"]]
    )
    lines += _section("Open deals", [_deal(deal) for deal in brief["deals"]])
    lines += _section("Open tasks", [_task(task) for task in brief["tasks"]])
    return "\n".join(lines)


def _section(title: str, items: list[str]) -> list[str]:
    if not items:
        return ["", f"*{title}*: none"]
    lines = ["", f"*{title}*", *(f"• {item}" for item in items[:MOST])]
    if len(items) > MOST:
        lines.append(f"And {len(items) - MOST} more.")
    return lines


def _deal(deal: dict) -> str:
    amount = None if deal["Amount"] is None else f"{deal['Amount']:,.0f}"
    text = _words(deal["Name"], deal["StageName"], amount, f"closes {deal['CloseDate']}")
    if deal["NextStep"]:
        text += f". Next step: {escape(deal['NextStep'])}"
    return "\n".join([text, *(f"    ◦ {escape(problem)}" for problem in deal["Problems"])])


def _task(task: dict) -> str:
    due = f"due {task['ActivityDate']}" if task["ActivityDate"] else "no due date"
    return _words(task["Subject"], due, task["Owner"])


def _words(*values: str | None) -> str:
    return escape(", ".join(value for value in values if value)) or "(no subject)"
