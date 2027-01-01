"""Work nobody has to ask for. Each job arrives as one message from the queue.

pipeline_summary, renewal_radar   weekly reports. Called every hour, they work in the chosen one
support_results                   what became of the cases, with and without a draft, weekly too
billing_check                     signed deals against Stripe, every day at the chosen hour
find_meetings, find_cases         look for what is new and queue one job for each
meeting_brief                     what to know before a meeting
case_triage                       a support case to a proposal, or to a person
customer_email                    an email to what it proposes, or to a person
question                          a question in Slack, answered in its thread
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import (
    billing,
    briefs,
    case_triage,
    crm,
    customer_email,
    pipeline,
    questions,
    renewals,
    support_results,
    telemetry,
)
from .client import SalesforceClient
from .config import ConfigError
from .deliveries import Deliveries
from .engine import Workflow
from .llm import Model, ModelError
from .operating import DAYS, Operating
from .server import build_server
from .slack import Slack, clock, escape

MOST = 10  # of each kind in a message, it has to be read in the elevator


@dataclass(frozen=True)
class Jobs:
    salesforce: SalesforceClient
    slack: Slack
    settings: Operating
    enqueue: Callable[[dict, str], None]
    deliveries: Deliveries
    workflow: Workflow | None = None
    model: Model | None = None
    salesforce_url: str = ""
    stripe: billing.Stripe | None = None
    proposals: Callable[[str], dict] | None = None  # by id, with how each one ended
    spent: Callable[[str, datetime, datetime], float | None] | None = None

    def run(self, message: dict) -> None:
        jobs = {
            "pipeline_summary": self.pipeline_summary,
            "renewal_radar": self.renewal_radar,
            "support_results": self.support_results,
            "billing_check": self.billing_check,
            "find_meetings": self.find_meetings,
            "meeting_brief": self.meeting_brief,
            "customer_email": self.customer_email,
            "question": self.question,
            "find_cases": self.find_cases,
            "case_triage": self.case_triage,
        }
        arguments = dict(message)
        name = arguments.pop("job", None)
        if name not in jobs:
            raise ValueError(f"Unknown job: {name}")
        jobs[name](**arguments)

    def pipeline_summary(self, scheduled_at: str) -> None:
        chosen = self.settings
        day = self._report_day(scheduled_at)
        if not chosen.summary_enabled or not day:
            return
        report = pipeline.review(self.salesforce, chosen.rules)
        text = escape(pipeline.summary(report) + self._not_billed(day))
        self.deliveries.once(
            f"summary {day}", lambda: self.slack.post(chosen.summary_channel, text)
        )

    def renewal_radar(self, scheduled_at: str) -> None:
        chosen = self.settings
        day = self._report_day(scheduled_at)
        if not chosen.renewals_enabled or not day:
            return
        report = renewals.review(self.salesforce, chosen.renewal_rules)
        text = escape(renewals.summary(report, chosen.renewals_days_ahead))
        self.deliveries.once(
            f"renewals {day}", lambda: self.slack.post(chosen.renewals_channel, text)
        )

    def support_results(self, scheduled_at: str) -> None:
        chosen = self.settings
        day = self._report_day(scheduled_at)
        if not chosen.results_enabled or not day:
            return
        now = datetime.fromisoformat(scheduled_at).astimezone(ZoneInfo(chosen.timezone))
        start, end = support_results.period(now)
        results = support_results.measure(
            self.salesforce,
            self.proposals,
            self.spent("case_triage", start, end),
            chosen.results_rules,
            start,
            end,
        )
        text = escape(support_results.summary(results))
        if self.deliveries.once(
            f"results {day}", lambda: self.slack.post(chosen.results_channel, text)
        ):
            support_results.record(results)

    def billing_check(self, scheduled_at: str) -> None:
        """Tells each gap once, and again when it changes or comes back."""
        chosen = self.settings
        now = datetime.fromisoformat(scheduled_at).astimezone(ZoneInfo(chosen.timezone))
        if not chosen.billing_enabled or now.hour != chosen.billing_hour:
            return
        gaps = self._gaps(now.date())
        found = {gap.key: gap for gap in gaps}
        told = json.loads(self.deliveries.recall("billing told") or "{}")
        fresh = [gap for gap in gaps if told.get(gap.key) != gap.what]
        listed, posted = fresh[: billing.MOST], False
        if listed:
            text = escape(billing.message(listed, len(fresh) - len(listed)))
            # The day is in the key, so what never got an answer is tried again tomorrow.
            posted = self.deliveries.once(
                f"billing {now.date()}", lambda: self.slack.post(chosen.billing_channel, text)
            )
        # What was solved is forgotten, to tell it again if it returns.
        told = {key: what for key, what in told.items() if key in found}
        if posted:
            told |= {gap.key: gap.what for gap in listed}
        self.deliveries.remember("billing told", json.dumps(told))

    def _gaps(self, today: date) -> list[billing.Gap]:
        if not self.stripe:
            raise ConfigError("Stripe is not connected, set stripe = true in Terraform")
        rules = self.settings.billing_rules
        return billing.find_gaps(self.salesforce, self.stripe.subscriptions(), rules, today)

    def _not_billed(self, today: date) -> str:
        """A line for the weekly summary. Without Stripe the rest of it is still useful."""
        if not self.settings.billing_enabled:
            return ""
        try:
            count = len(self._gaps(today))
        except (billing.StripeError, ConfigError):
            return "\n\nWhat Stripe bills could not be checked."
        return f"\n\nSigned deals that do not match what Stripe bills: {count}." if count else ""

    def _report_day(self, scheduled_at: str) -> date | None:
        """The day in the team's time zone, when this is the hour of the weekly reports."""
        chosen = self.settings
        now = datetime.fromisoformat(scheduled_at).astimezone(ZoneInfo(chosen.timezone))
        due = (chosen.summary_day, chosen.summary_hour) == (DAYS[now.weekday()], now.hour)
        return now.date() if due else None

    def find_meetings(self, scheduled_at: str, every_minutes: int) -> None:
        if not self.settings.briefs_enabled:
            return
        # Counted from the scheduled time, so a late or repeated run sees the same meetings
        # and consecutive runs leave no gap between them.
        start = datetime.fromisoformat(scheduled_at) + timedelta(
            minutes=self.settings.briefs_minutes_ahead
        )
        end = start + timedelta(minutes=every_minutes)
        for meeting in crm.list_meetings(self.salesforce, start, end, limit=None):
            self.enqueue({"job": "meeting_brief", "event_id": meeting["Id"]}, meeting["Id"])

    def meeting_brief(self, event_id: str) -> None:
        meeting = crm.find_meeting(self.salesforce, event_id)
        if not meeting or not self.settings.briefs_enabled:  # cancelled or turned off since
            return
        brief = briefs.prepare(self.salesforce, meeting["AccountId"], self.settings.rules)
        email = meeting.get("OwnerEmail")
        person = self.slack.user_id(email) if email else None
        text = brief_text(meeting, brief)
        if not person:
            text = f"For {escape(meeting['Owner'] or 'nobody assigned')}\n{text}"
        channel = person or self.settings.briefs_channel
        # A meeting that moves gets a new brief.
        self.deliveries.once(
            f"brief {event_id} {meeting['StartDateTime']}", lambda: self.slack.post(channel, text)
        )

    def customer_email(self, mail: dict) -> None:
        chosen = self.settings
        if not chosen.emails_enabled:
            return
        email = customer_email.Mail.model_validate(mail)
        key = f"email {email.id}"
        # The same email can arrive twice. The model could read it in another way the second time.
        if self.deliveries.has(key):
            return
        proposals, problems = customer_email.work_out(
            self.salesforce, self.model, email, chosen.emails_activities_enabled
        )
        for proposal in proposals:
            self.workflow.start(proposal)
        text = (
            f"*An email needs a person*: {escape(email.subject) or '(no subject)'}\n"
            f"From {escape(email.sender)}\n{escape('. '.join(problems))}"
        )
        self.deliveries.once(
            key, lambda: self.slack.post(chosen.emails_channel, text) if problems else None
        )

    def find_cases(self, scheduled_at: str, every_minutes: int) -> None:
        if not self.settings.cases_enabled:
            return
        end = datetime.fromisoformat(scheduled_at)
        start = end - timedelta(minutes=every_minutes)
        for case_id in crm.list_new_cases(self.salesforce, start, end):
            self.enqueue({"job": "case_triage", "case_id": case_id}, case_id)

    def case_triage(self, case_id: str) -> None:
        chosen, key = self.settings, f"case {case_id}"
        if not chosen.cases_enabled or self.deliveries.has(key):
            return
        topics = [case_triage.Topic.read(line) for line in chosen.cases_topics]
        try:
            proposal = case_triage.propose(
                self.salesforce, self.model, case_id, topics, chosen.cases_articles
            )
        except case_triage.NeedsPerson as problem:
            text = f"*A case needs a person*: <{self.salesforce_url}/{case_id}|open it>\n{problem}"
            self.deliveries.once(key, lambda: self.slack.post(chosen.cases_channel, text))
            return
        if proposal:
            self.workflow.start(proposal)
        self.deliveries.once(key, lambda: None)

    def question(self, event: str, channel: str, user: str, thread: str, text: str) -> None:
        chosen = self.settings
        if not chosen.questions_enabled:
            return
        if channel not in chosen.questions_channels and not (
            channel.startswith("D") and user in chosen.questions_people
        ):
            said = "I do not answer here. Whoever manages the settings can add this channel or you."
        elif self._over_the_limit(event, user):
            said = "That is the limit of questions for today."
        else:
            said = self._answer(event, user, text)
        self.deliveries.once(
            f"answer {event}", lambda: self.slack.post(channel, said, thread=thread)
        )

    def _over_the_limit(self, event: str, user: str) -> bool:
        day, chosen = f"{datetime.now(UTC):%Y-%m-%d}", self.settings
        counted = []
        # A message that is tried again is still one question.
        if not self.deliveries.once(
            f"asked {event}",
            lambda: counted.extend(
                [
                    self.deliveries.count(f"questions {day} {user}") > chosen.questions_per_person,
                    self.deliveries.count(f"questions {day}") > chosen.questions_per_day,
                ]
            ),
        ):
            return False
        return any(counted)

    def _answer(self, event: str, user: str, text: str) -> str:
        server = build_server(
            lambda: self.salesforce,
            self.settings.rules,
            self.workflow,
            renewal_rules=self.settings.renewal_rules,
            person=lambda: self.slack.name(user),
        )
        with telemetry.operation("question") as record:
            try:
                found = questions.answer(
                    text,
                    server,
                    self.model,
                    once=lambda run: self.deliveries.once(f"proposed {event}", run),
                )
            except (ModelError, questions.NoAnswer) as problem:
                record["refused"] = 1
                record["problem"] = type(problem).__name__
                return "I have no answer that Salesforce backs. Try asking it in another way."
            record["tools"] = ",".join(found.tools)
            record["found"] = found.found
        links = [
            f"• <{self.salesforce_url}/{one}|{escape(name)}>" for one, name in found.links.items()
        ]
        return "\n".join([escape(found.text), *links])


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
