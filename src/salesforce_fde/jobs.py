"""Work nobody has to ask for. Each job arrives as one message from the queue.

pipeline_summary, renewal_radar   weekly reports. Called every hour, they work in the chosen one
find_prospects                    new leads and accounts to research, and how the day before went
research_prospect                 what the website of one of them says
support_results                   what became of the cases, with and without a draft, weekly too
order_watch                       who stopped buying and what is time to order again, weekly too
commissions                       of the month before, and what goes back to customers
health                            whether all of these ran, every day
billing_check                     signed deals against Stripe, every day at the chosen hour
find_meetings, find_cases         look for what is new and queue one job for each
meeting_brief                     what to know before a meeting
case_triage                       a support case to a proposal, or to a person
customer_email                    an email to what it proposes, or to a person
call_ended                        what happened in a phone call, and what it changes in the deal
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
    call_notes,
    case_triage,
    commissions,
    crm,
    customer_email,
    orders,
    phone,
    pipeline,
    prospects,
    questions,
    renewals,
    support_results,
    telemetry,
)
from .client import SalesforceClient
from .config import ConfigError
from .deliveries import Deliveries
from .engine import Workflow
from .health import Health
from .llm import Model, ModelError
from .operating import DAYS, Operating
from .server import build_server
from .slack import Slack, clock, escape
from .web import SiteProblem, Web, open_page

JOBS = (
    "pipeline_summary",
    "renewal_radar",
    "find_prospects",
    "research_prospect",
    "support_results",
    "billing_check",
    "order_watch",
    "commissions",
    "health",
    "find_meetings",
    "meeting_brief",
    "customer_email",
    "call_ended",
    "question",
    "find_cases",
    "case_triage",
)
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
    research: prospects.Research | None = None
    web: Web = open_page
    calls: phone.Calls | None = None

    def run(self, message: dict) -> None:
        arguments = dict(message)
        name = arguments.pop("job", None)
        if name not in JOBS:
            raise ValueError(f"Unknown job: {name}")
        health = Health(self.deliveries)
        try:
            getattr(self, name)(**arguments)
        except Exception as error:
            health.failed(name, error)
            raise
        health.ran(name)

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

    def find_prospects(self, scheduled_at: str) -> None:
        """Picks the ones of the day once, so a second try cannot go over the limit."""
        chosen = self.settings
        now = datetime.fromisoformat(scheduled_at).astimezone(ZoneInfo(chosen.timezone))
        if not chosen.prospects_enabled or now.hour != chosen.prospects_hour:
            return
        today, key = now.date(), f"day {now.date()}"
        if not (plan := self.research.get(key)):
            since = now - timedelta(days=chosen.prospects_window_days)
            found = crm.list_prospects(self.salesforce, chosen.prospects_tables, since)
            waiting = [record for record in found if self.research.pending(record, today)]
            picked = waiting[: chosen.prospects_daily_limit]
            plan = {
                "records": [[record["Table"], record["Id"]] for record in picked],
                "waiting": len(waiting) - len(picked),
            }
            self.research.put(key, **plan)
        for table, record_id in plan["records"]:
            work = {"job": "research_prospect", "table": table, "record_id": record_id}
            self.enqueue(work | {"day": f"{today}"}, record_id)
        self._report_prospects(today - timedelta(days=1))

    def research_prospect(self, table: str, record_id: str, day: str) -> None:
        chosen = self.settings
        record = crm.find_prospect(self.salesforce, table, record_id)
        if not chosen.prospects_enabled or not record:
            return
        if not self.research.pending(record, date.fromisoformat(day)):
            return
        state = {"name": record["Name"], "website": record["Website"], "day": day}
        saved = self.research.get(record_id)
        tries = int(saved["tries"]) if saved.get("website") == record["Website"] else 0
        try:
            found = prospects.investigate(
                self.salesforce, self.model, record, chosen.prospects_rules, self.web
            )
        except prospects.LeftOut as problem:
            self.research.put(record_id, **state, done=True, tries=tries, why=str(problem))
            return
        except (SiteProblem, ModelError) as problem:
            tries += 1
            done = tries >= prospects.MOST_TRIES
            self.research.put(record_id, **state, done=done, tries=tries, why=str(problem))
            return
        if found.proposal:
            self.workflow.start(found.proposal)
        else:
            lines = [f"*{record['Name']} ({found.site})*: fit {found.score} of 100", *found.lines]
            lines.append("Nothing to fill in Salesforce")
            text = escape("\n".join(lines))
            self.deliveries.once(
                f"prospect {record_id} {found.site}",
                lambda: self.slack.post(chosen.prospects_channel, text),
            )
        facts = [fact.model_dump() for fact in found.facts]
        result = {"score": found.score, "reasons": found.reasons, "facts": facts}
        self.research.put(record_id, **state, done=True, tries=tries, **result)

    def _report_prospects(self, day: date) -> None:
        """The ones that said nothing, in one message. The others have their own."""
        plan = self.research.get(f"day {day}")
        states = [self.research.get(record_id) for _, record_id in plan.get("records", [])]
        left = [one for one in states if one.get("why")]
        waiting = int(plan.get("waiting", 0))
        if not left and not waiting:
            return
        lines = [f"Prospect research of {day}: {len(states)} companies, {len(left)} left out."]
        for one in left:
            again = "" if one["done"] else ". It will be tried again"
            lines.append(f"  - {one['name']}: {one['why']}{again}")
        if waiting:
            lines.append(f"{waiting} more had to wait, the limit of the day is in the settings.")
        text = escape("\n".join(lines))
        self.deliveries.once(
            f"prospects {day}", lambda: self.slack.post(self.settings.prospects_channel, text)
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

    def order_watch(self, scheduled_at: str) -> None:
        chosen = self.settings
        day = self._report_day(scheduled_at)
        if not chosen.orders_enabled or not day:
            return
        report = orders.review(self.salesforce, chosen.orders_rules, day)
        text = escape(orders.summary(report, chosen.orders_rules))
        self.deliveries.once(f"orders {day}", lambda: self.slack.post(chosen.orders_channel, text))

    def commissions(self, scheduled_at: str) -> None:
        """Some days into the month, when the deals of the last one have their final numbers."""
        chosen = self.settings
        now = datetime.fromisoformat(scheduled_at).astimezone(ZoneInfo(chosen.timezone))
        due = (now.day, now.hour) == (chosen.commissions_day, chosen.summary_hour)
        if not chosen.commissions_enabled or not due:
            return
        held = frozenset()
        if chosen.billing_enabled:
            held = frozenset(gap.deal["Id"] for gap in self._gaps(now.date()))
        text = commissions.report(self.salesforce, chosen.commissions_rules, now.date(), held)
        self.deliveries.once(
            f"commissions {now.date()}",
            lambda: self.slack.post(chosen.commissions_channel, escape(text)),
        )

    def health(self, scheduled_at: str) -> None:
        chosen = self.settings
        now = datetime.fromisoformat(scheduled_at).astimezone(ZoneInfo(chosen.timezone))
        if not chosen.health_enabled or now.hour != chosen.health_hour:
            return
        text = Health(self.deliveries).report(list(JOBS))
        self.deliveries.once(
            f"health {now.date()}", lambda: self.slack.post(chosen.health_channel, text)
        )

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

    def call_ended(self, call_id: str) -> None:
        """Nobody has to listen to the call again: what was done, what is pending and what was
        said, and when it is about the only open deal, the change that it proposes."""
        chosen, call = self.settings, self.calls.get(call_id)
        if not chosen.phone_enabled or not call:
            return
        how = {"goodbye": "ended well", "person": "went to a person", "message": "left a message"}
        lines = [f"*A phone call {how.get(call.ended, 'was cut')}*", escape(call.summary())]
        if call.messages or not call.known:
            lines.append(f"Number: {escape(call.number) or 'hidden'}")
        said = escape(call.transcript())
        lines.append(f"```{said[:2500]}```" if said else "Nothing was said")
        text = "\n".join(lines)
        if self.deliveries.once(
            f"call {call_id}", lambda: self.slack.post(chosen.phone_channel, text)
        ):
            telemetry.report("phone", call.ended or "cut", calls=1, turns=len(call.turns) // 2)
        if call.known and chosen.call_notes_enabled and self.workflow:
            self._propose_from_call(call)

    def _propose_from_call(self, call: phone.Call) -> None:
        deals = crm.list_opportunities(self.salesforce, account_id=call.known.account_id)
        key = f"call notes {call.id}"
        if len(deals) != 1 or self.deliveries.has(key):
            return
        try:
            reading = call_notes.propose(
                self.salesforce,
                self.model,
                deals[0]["Id"],
                call.transcript(),
                "phone-call",
                phone.NOTES,
            )
        except ValueError:  # the call changes nothing in the deal, like most of them
            self.deliveries.once(key, lambda: None)
            return
        self.deliveries.once(key, lambda: self.workflow.start(reading["proposal"]))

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
