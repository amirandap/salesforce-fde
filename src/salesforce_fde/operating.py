"""Settings the team changes without a release: channels, approvers, schedules and rules.

Every save is a new version in the table, so the history is the data itself.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from zoneinfo import available_timezones

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import billing, commissions, orders, phone, prospects, renewals, support_results
from .customer_email import ROUTES
from .pipeline import Rules

Channel = Annotated[str, Field(pattern=r"^[CG][A-Z0-9]{8,}$")]
Person = Annotated[str, Field(pattern=r"^[UW][A-Z0-9]{8,}$")]
# The same as the fields of the intake of email, which reads them from this table.
MailRoute = Annotated[
    str, Field(pattern=r"^\s*[^\s@=]+@[^\s@=]+\s*=\s*[a-z][a-z0-9_]*\s*$", max_length=400)
]
Domain = Annotated[str, Field(pattern=r"^(?i:[a-z0-9-]+(\.[a-z0-9-]+)+)$", max_length=253)]
Address = Annotated[str, Field(pattern=r"^[^\s@=]+@[^\s@=]+$", max_length=320)]
TopicLine = Annotated[str, Field(pattern=r"^[^>]{2,80}>[^>]{2,80}$")]
Line = Annotated[str, Field(pattern=r"\w", max_length=200)]
CallText = Annotated[str, Field(pattern=r"^[^=]{2,80}=\s*\S.*$", max_length=500)]
RateLine = Annotated[str, Field(pattern=r"^[^=]{2,120}=\s*\d{1,2}(\.\d{1,3})?\s*%?\s*$")]
_STEP = r"\s*\d{1,9}\s*:\s*\d{1,2}(\.\d{1,3})?\s*%?\s*"
RebateLine = Annotated[str, Field(pattern=rf"^[^=]{{2,120}}={_STEP}(,{_STEP})*$", max_length=400)]
# Many companies write one of these as their website. None of them says anything about the company.
_SHARED = (
    "facebook.com instagram.com linkedin.com x.com youtube.com linktr.ee wa.me google.com "
    "gmail.com outlook.com hotmail.com yahoo.com icloud.com"
).split()
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_SLACK_ID = "Use the Slack id, like C0123456789 or U0123456789"
_FORMS = {
    "cases_topics": "Write each one like this: Billing > Name of the queue",
    "cases_articles": "Use a code like en_US",
    "mail_routes": "Write each one like this: sales@company.com = call_to_crm",
    "mail_domains": "Write only the domain, like customer.com",
    "billing_currency": "Use a code like USD",
    "prospects_activities": "Write words, with commas between ways to say the same",
    "prospects_countries": "Write words, with commas between ways to say the same",
    "prospects_avoid": "Write words, with commas between ways to say the same",
    "prospects_shared_sites": "Write only the domain, like facebook.com",
    "phone_stages": "Write each one like this: Negotiation/Review = We are finishing the contract",
    "phone_notices": "Write each one like this: 213, 310, 415 = What to say to them",
    "commissions_rates": "Write each one like this: Dana Ruiz = 5",
    "commissions_rebates": "Write each one like this: Customer = 50000: 2, 100000: 3.5",
    "mail_own": "Write a whole address, like alerts@company.com",
}


class Operating(BaseModel):
    """Everything starts turned off. Nothing is posted until someone picks a channel."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    summary_enabled: bool = False
    summary_channel: Channel | None = None
    summary_day: Literal[DAYS] = "monday"
    summary_hour: int = Field(8, ge=0, le=23)
    timezone: str = "America/New_York"

    renewals_enabled: bool = False
    renewals_channel: Channel | None = None
    renewals_days_ahead: int = Field(90, ge=7, le=365)
    renewals_idle_days: int = Field(30, ge=1, le=365)

    billing_enabled: bool = False
    billing_channel: Channel | None = None
    billing_hour: int = Field(8, ge=0, le=23)
    billing_currency: str = Field("USD", pattern=r"^[A-Z]{3}$")
    billing_tolerance: int = Field(1, ge=0, le=20)
    billing_grace_days: int = Field(7, ge=0, le=90)
    billing_look_back_days: int = Field(365, ge=30, le=1500)

    briefs_enabled: bool = False
    briefs_channel: Channel | None = None
    briefs_minutes_ahead: int = Field(60, ge=15, le=1440)

    approvals_enabled: bool = False
    approvals_channel: Channel | None = None
    approvers: list[Person] = Field(default=[], max_length=50)
    approval_hours: int = Field(24, ge=1, le=168)
    senior_amount: int | None = Field(None, ge=1)
    senior_discount: int | None = Field(None, ge=1, le=100)
    senior_approvers: list[Person] = Field(default=[], max_length=50)
    call_notes_enabled: bool = False
    deal_notes_enabled: bool = False
    emails_enabled: bool = False
    emails_channel: Channel | None = None
    emails_activities_enabled: bool = False
    mail_routes: list[MailRoute] = Field(default=[], max_length=50)
    mail_domains: list[Domain] = Field(default=[], max_length=500)
    mail_own: list[Address] = Field(default=[], max_length=50)

    questions_enabled: bool = False
    questions_channels: list[Channel] = Field(default=[], max_length=50)
    questions_people: list[Person] = Field(default=[], max_length=200)
    questions_per_person: int = Field(20, ge=1, le=500)
    questions_per_day: int = Field(200, ge=1, le=5000)

    cases_enabled: bool = False
    cases_channel: Channel | None = None
    cases_topics: list[TopicLine] = Field(default=[], max_length=30)
    cases_articles: str | None = Field(None, pattern=r"^[a-z]{2,3}(_[A-Z]{2})?$")

    results_enabled: bool = False
    results_channel: Channel | None = None
    results_case_cost: int | None = Field(None, ge=1, le=10_000)
    results_minimum: int = Field(30, ge=10, le=1000)

    prospects_enabled: bool = False
    prospects_channel: Channel | None = None
    prospects_hour: int = Field(7, ge=0, le=23)
    prospects_leads: bool = True
    prospects_accounts: bool = True
    prospects_daily_limit: int = Field(20, ge=1, le=200)
    prospects_window_days: int = Field(14, ge=2, le=60)
    prospects_pages: int = Field(4, ge=1, le=8)
    prospects_activities: list[Line] = Field(default=[], max_length=50)
    prospects_countries: list[Line] = Field(default=[], max_length=50)
    prospects_avoid: list[Line] = Field(default=[], max_length=50)
    prospects_fewest: int = Field(10, ge=1, le=1_000_000)
    prospects_most: int = Field(500, ge=1, le=1_000_000)
    prospects_activity_points: int = Field(50, ge=0, le=100)
    prospects_country_points: int = Field(25, ge=0, le=100)
    prospects_size_points: int = Field(25, ge=0, le=100)
    prospects_shared_sites: list[Domain] = Field(default=_SHARED, max_length=200)

    orders_enabled: bool = False
    orders_channel: Channel | None = None
    orders_times_late: int = Field(2, ge=2, le=10)
    orders_quiet_days: int = Field(21, ge=7, le=180)
    orders_drop_percent: int = Field(40, ge=10, le=95)
    orders_period_days: int = Field(90, ge=30, le=180)
    orders_smallest: int = Field(1000, ge=1, le=10_000_000)

    commissions_enabled: bool = False
    commissions_channel: Channel | None = None
    commissions_day: int = Field(3, ge=1, le=28)
    commissions_rates: list[RateLine] = Field(default=[], max_length=300)
    commissions_rebates: list[RebateLine] = Field(default=[], max_length=300)

    health_enabled: bool = False
    health_channel: Channel | None = None
    health_hour: int = Field(8, ge=0, le=23)

    phone_enabled: bool = False
    phone_channel: Channel | None = None
    phone_company: str | None = Field(None, max_length=80)
    phone_notice: str = Field(
        "You are talking to an automated assistant, and it writes down what you say.",
        min_length=20,
        max_length=500,
    )
    phone_notices: list[CallText] = Field(default=[], max_length=60)
    phone_record: bool = False
    phone_proof: Literal["account_number", "postal_code"] = "account_number"
    phone_first_hour: int = Field(9, ge=0, le=23)
    phone_last_hour: int = Field(17, ge=0, le=23)
    phone_minutes: Literal[15, 30, 60] = 30
    phone_stages: list[CallText] = Field(default=[], max_length=30)

    idle_days: int = Field(14, ge=1, le=365)
    closing_days: int = Field(30, ge=1, le=365)

    @property
    def rules(self) -> Rules:
        return Rules(idle_days=self.idle_days, closing_days=self.closing_days)

    @property
    def renewal_rules(self) -> renewals.Rules:
        return renewals.Rules(self.renewals_days_ahead, self.renewals_idle_days)

    @property
    def billing_rules(self) -> billing.Rules:
        return billing.Rules(
            self.billing_currency,
            self.billing_tolerance,
            self.billing_grace_days,
            self.billing_look_back_days,
        )

    @property
    def results_rules(self) -> support_results.Rules:
        return support_results.Rules(self.results_case_cost, self.results_minimum)

    @property
    def prospects_tables(self) -> list[str]:
        wanted = {"Lead": self.prospects_leads, "Account": self.prospects_accounts}
        return [table for table, chosen in wanted.items() if chosen]

    @property
    def prospects_rules(self) -> prospects.Rules:
        return prospects.Rules(
            tuple(self.prospects_activities),
            tuple(self.prospects_countries),
            tuple(self.prospects_avoid),
            self.prospects_fewest,
            self.prospects_most,
            self.prospects_activity_points,
            self.prospects_country_points,
            self.prospects_size_points,
            self.prospects_pages,
            tuple(self.prospects_shared_sites),
        )

    @property
    def orders_rules(self) -> orders.Rules:
        return orders.Rules(
            self.orders_times_late,
            self.orders_quiet_days,
            self.orders_drop_percent,
            self.orders_period_days,
            self.orders_smallest,
        )

    @property
    def commissions_rules(self) -> commissions.Rules:
        return commissions.Rules(tuple(self.commissions_rates), tuple(self.commissions_rebates))

    @property
    def phone_rules(self) -> phone.Rules:
        return phone.Rules(
            self.timezone,
            self.phone_proof,
            self.phone_first_hour,
            self.phone_last_hour,
            self.phone_minutes,
            tuple(self.phone_stages),
        )

    @property
    def offers(self) -> frozenset[str]:
        """The tools with a model that assistants get."""
        names = ("call_notes", "deal_notes")
        return frozenset(name for name in names if getattr(self, f"{name}_enabled"))

    def can_approve(self, proposal: dict) -> list[str]:
        """Above the limits, only the people for big deals. Below them, they can decide too."""
        over = (
            self.senior_amount is not None and (proposal.get("amount") or 0) >= self.senior_amount
        ) or (
            self.senior_discount is not None
            and (proposal.get("discount") or 0) >= self.senior_discount
        )
        return self.senior_approvers if over else [*self.approvers, *self.senior_approvers]


class InvalidSettings(Exception):
    def __init__(self, fields: dict[str, str]):
        super().__init__(", ".join(fields))
        self.fields = fields


class Conflict(Exception):
    """Someone saved while this person was editing."""


def parse(values: dict) -> Operating:
    try:
        settings = Operating(**values)
    except ValidationError as error:
        raise InvalidSettings({str(e["loc"][0]): _hint(e) for e in error.errors()}) from None
    problems = {}
    posting = "summary renewals billing briefs approvals emails cases results prospects phone "
    posting += "orders commissions health"
    for name in posting.split():
        if getattr(settings, f"{name}_enabled") and not getattr(settings, f"{name}_channel"):
            problems[f"{name}_channel"] = "Pick a channel before turning this on"
    if settings.approvals_enabled and not settings.approvers:
        problems["approvers"] = "Someone has to be able to approve"
    for name in ("call_notes", "deal_notes", "emails", "cases", "prospects"):
        if getattr(settings, f"{name}_enabled") and not settings.approvals_enabled:
            problems[f"{name}_enabled"] = "Turn on proposed changes first"
    if settings.cases_enabled and not settings.cases_topics:
        problems["cases_topics"] = "Write at least one topic and its queue"
    if settings.commissions_enabled and not settings.commissions_rates:
        problems["commissions_rates"] = "Write at least one rate, or one for Everyone"
    for name in ("commissions_rates", "commissions_rebates"):
        names = [" ".join(line.split("=")[0].split()).lower() for line in getattr(settings, name)]
        if repeated := next((one for one in names if names.count(one) > 1), None):
            problems[name] = f"{repeated} is there twice"
    if settings.phone_enabled and not (settings.phone_company or "").strip():
        problems["phone_company"] = "Write the name that the assistant says when it answers"
    if settings.phone_first_hour >= settings.phone_last_hour:
        problems["phone_last_hour"] = "It has to be later than the first one"
    if settings.prospects_enabled:
        problems |= _prospects_problems(settings)
    if problem := _routes_problem(settings.mail_routes):
        problems["mail_routes"] = problem
    if settings.emails_activities_enabled and not settings.emails_enabled:
        problems["emails_activities_enabled"] = "Turn on the emails first"
    if settings.questions_enabled and not (
        settings.questions_channels or settings.questions_people
    ):
        problems["questions_channels"] = "Pick where or who before turning this on"
    limited = settings.senior_amount is not None or settings.senior_discount is not None
    if limited and not settings.senior_approvers:
        problems["senior_approvers"] = "Someone has to be able to approve the big ones"
    if settings.timezone not in available_timezones():
        problems["timezone"] = "Use a name like America/New_York"
    if problems:
        raise InvalidSettings(problems)
    return settings


def _prospects_problems(settings: Operating) -> dict[str, str]:
    problems = {}
    if not settings.prospects_activities:
        problems["prospects_activities"] = "Write what a good customer does"
    if not settings.prospects_tables:
        problems["prospects_leads"] = "Pick leads, accounts or both"
    if settings.prospects_fewest > settings.prospects_most:
        problems["prospects_most"] = "It has to be at least the fewest employees"
    country = settings.prospects_country_points if settings.prospects_countries else 0
    if not (settings.prospects_activity_points or country or settings.prospects_size_points):
        problems["prospects_activity_points"] = "Something has to be worth points"
    return problems


def _routes_problem(lines: list[str]) -> str | None:
    seen = set()
    for line in lines:
        address, _, route = (part.strip().lower() for part in line.partition("="))
        if route not in ROUTES:
            return f"{route} is not one of {', '.join(ROUTES)}"
        if address in seen:
            return f"{address} is there twice"
        seen.add(address)
    return None


def _hint(error: Any) -> str:
    if error["type"] != "string_pattern_mismatch":
        return error["msg"]
    return _FORMS.get(error["loc"][0], _SLACK_ID)


class SettingsTable:
    """`scope` is always "team". `version` goes up by one with every save."""

    def __init__(self, table: Any):
        self._table = table

    def current(self) -> Operating:
        latest = self.history(1)
        return parse(latest[0]["values"]) if latest else Operating()

    def history(self, limit: int = 20) -> list[dict]:
        found = self._table.query(
            KeyConditionExpression=Key("scope").eq("team"),
            ScanIndexForward=False,
            ConsistentRead=True,
            Limit=limit,
        )
        return [_plain(item) for item in found["Items"]]

    def save(self, values: dict, based_on: int, by: str) -> int:
        """`based_on` is the version the person was looking at."""
        settings = parse(values)
        version = based_on + 1
        item = {
            "scope": "team",
            "version": version,
            "values": settings.model_dump(),
            "saved_by": by,
            "saved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        latest = self.history(1)
        if (latest[0]["version"] if latest else 0) != based_on:
            raise Conflict
        try:
            self._table.put_item(Item=item, ConditionExpression="attribute_not_exists(version)")
        except ClientError as error:
            if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise Conflict from None
            raise
        return version


def _plain(item: dict) -> dict:
    """DynamoDB returns every number as a Decimal, and all of these are whole."""
    values = {
        name: int(value) if isinstance(value, Decimal) else value
        for name, value in item["values"].items()
    }
    return {**item, "version": int(item["version"]), "values": values}
