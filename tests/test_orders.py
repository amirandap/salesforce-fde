from datetime import UTC, date, datetime, timedelta

import boto3
import pytest

from evals.sample_org import SampleOrg
from salesforce_fde import commissions, orders
from salesforce_fde.deliveries import Deliveries
from salesforce_fde.health import EXPECTED, Health
from salesforce_fde.jobs import JOBS, Jobs
from salesforce_fde.operating import InvalidSettings, Operating, parse

TODAY = date(2026, 12, 28)
RULES = orders.Rules()
SETTINGS = Operating(
    orders_enabled=True,
    orders_channel="C0ORDERS01",
    commissions_enabled=True,
    commissions_channel="C0MONEY001",
    commissions_rates=["Everyone = 5"],
    health_enabled=True,
    health_channel="C0HEALTH01",
)


class Slack:
    def __init__(self):
        self.posts = []

    def post(self, channel, text):
        self.posts.append((channel, text))


@pytest.fixture
def deliveries(aws):
    return Deliveries(boto3.resource("dynamodb").Table("deliveries"))


@pytest.fixture
def jobs(deliveries):
    return Jobs(SampleOrg(), Slack(), SETTINGS, None, deliveries)


def rows(*days, amount=1000, account="A"):
    who = {"AccountId": account, "Account": "Acme", "Owner": "Ana"}
    return [who | {"EffectiveDate": str(day), "TotalAmount": amount} for day in days]


def days(count, every, last_ago):
    last = TODAY - timedelta(days=last_ago)
    return [last - timedelta(days=every * n) for n in reversed(range(count))]


# The numbers of the sample were worked out by hand.


def test_finds_who_stopped_who_buys_less_and_what_is_due():
    report = orders.review(SampleOrg(), RULES, TODAY)
    assert report["customers"] == 3  # the one with two orders has no rhythm yet
    [quiet] = report["quiet"]
    assert (quiet["Account"], quiet["Gap"], quiet["Silence"]) == ("Northwind Freight", 14, 79)
    assert quiet["Bought"] == 13_500
    [less] = report["less"]
    assert (less["Account"], less["Before"], less["Now"]) == ("Harbor & Pine Hotels", 27000, 8000)
    [due] = report["due"]  # a draft and a return of the same product do not count
    assert (due["Product"], due["Quantity"], due["Next"]) == ("Hex bolts M8", 400, "2026-12-31")


@pytest.mark.parametrize(
    ("every", "silence", "late"),
    [(7, 21, False), (7, 22, True), (30, 60, False), (30, 61, True), (90, 100, False)],
)
def test_each_one_is_late_by_their_own_rhythm(every, silence, late):
    found = orders._quiet(rows(*days(4, every, silence)), RULES, TODAY)
    assert bool(found) == late


def test_a_drop_has_to_matter():
    small = rows(*days(4, 30, 100), amount=100)
    assert orders._less(small, RULES, TODAY) is None
    assert orders._less(rows(*days(4, 30, 100)), RULES, TODAY)["Now"] == 0


@pytest.mark.parametrize(
    ("when", "due"),
    [
        (days(4, 28, 21), True),  # in a week
        (days(4, 28, 20), False),  # in eight days
        (days(4, 28, 42), True),  # two weeks ago
        (days(4, 28, 43), False),  # they already decided
        (days(2, 28, 28), False),
        (days(6, 2, 2), False),  # almost every day
        ([TODAY - timedelta(days=n) for n in (90, 80, 30)], False),  # no regular times
    ],
)
def test_only_what_is_bought_at_regular_times(when, due):
    lines = [{"OrderEffectiveDate": str(day), "Product2": "Tape", "Quantity": 5} for day in when]
    assert bool(orders._due(lines, rows(TODAY)[0], TODAY)) == due


def test_says_when_there_is_nothing_to_compare():
    empty = {"date": "2026-12-28", "customers": 0, "quiet": [], "less": [], "due": []}
    assert "no customer has enough orders" in orders.summary(empty, RULES)


def test_commissions_by_hand():
    rules = commissions.Rules(("dana  ruiz = 5", "Everyone = 1"))
    text = commissions.report(SampleOrg(), rules, date(2026, 12, 3))
    assert "Dana Ruiz: 1,600.00" in text
    assert "5% of 32,000 is 1,600.00" in text
    held = frozenset({"006000000000002AAA"})
    text = commissions.report(SampleOrg(), rules, date(2026, 12, 3), held)
    assert "Dana Ruiz: 0" in text and "1,600.00 waits until Stripe" in text
    nobody = commissions.Rules(("Ana = 5",))
    assert "has no rate" in commissions.report(SampleOrg(), nobody, date(2026, 12, 3))


@pytest.mark.parametrize(
    ("levels", "said"),
    [
        ("8000: 2, 9000: 5", "2% is 160.00"),
        ("5000: 1.5, 8000: 2.25", "2.25% is 180.00"),
        ("8001: 2", "nothing, the first level is 8,001"),
    ],
)
def test_the_level_reached_applies_to_everything(levels, said):
    rules = commissions.Rules(("Everyone = 1",), (f"Harbor & Pine Hotels = {levels}",))
    assert said in commissions.report(SampleOrg(), rules, date(2027, 1, 3))
    assert "Given back" not in commissions.report(SampleOrg(), rules, date(2027, 2, 3))


def test_periods_cross_the_year():
    assert commissions.last_month(date(2027, 1, 3)) == (date(2026, 12, 1), date(2026, 12, 31))
    assert commissions.last_quarter(date(2027, 1, 3)) == (date(2026, 10, 1), date(2026, 12, 31))


def test_half_a_cent_goes_up():
    assert str(commissions._part(commissions.Decimal("0.5"), commissions.Decimal(1))) == "0.01"


def test_each_report_goes_once_at_its_time(jobs):
    for hour in ("12", "13", "13", "14"):  # 13 UTC is 8 in New York
        jobs.run({"job": "order_watch", "scheduled_at": f"2026-12-28T{hour}:00:00Z"})
        jobs.run({"job": "commissions", "scheduled_at": f"2026-12-03T{hour}:00:00Z"})
    assert [channel for channel, _ in jobs.slack.posts] == ["C0ORDERS01", "C0MONEY001"]
    assert "Harbor &amp; Pine" in jobs.slack.posts[0][1]


# Whether everything runs


def test_says_that_all_is_well_and_what_is_not(deliveries):
    now = datetime(2026, 12, 28, 13, tzinfo=UTC)
    health = Health(deliveries, lambda: now)
    assert health.report(["find_cases"]).startswith("Everything ran")  # the first day
    for job in EXPECTED:
        health.ran(job)
    for _ in range(2):
        health.failed("find_cases", TimeoutError("with the name of a customer"))
    now += timedelta(hours=2, minutes=30)
    text = health.report(["find_cases"])
    assert "Find cases has not run since 2026-12-28 13:00 UTC" in text
    assert "Find cases failed 2 times on 2026-12-28. Last error: TimeoutError" in text
    assert "customer" not in text and "Pipeline summary" not in text


def test_a_schedule_that_never_started_shows_up(deliveries):
    now = datetime(2026, 12, 28, 13, tzinfo=UTC)
    health = Health(deliveries, lambda: now)
    health.report([])
    now += timedelta(days=1)
    assert "Find cases has never run" in health.report([])


def test_a_job_that_fails_is_counted_and_still_fails(jobs, deliveries):
    with pytest.raises(ValueError):
        jobs.run({"job": "order_watch", "scheduled_at": "not a date"})
    day = datetime.now(UTC).date()
    assert deliveries.times(f"failed order_watch {day}") == 1
    assert deliveries.recall("ran order_watch") is None
    jobs.run({"job": "health", "scheduled_at": "2026-12-28T13:00:00Z"})
    assert "Order watch failed once" in jobs.slack.posts[0][1]


def test_every_job_can_run():
    assert all(callable(getattr(Jobs, name)) for name in JOBS)
    assert set(EXPECTED) <= set(JOBS)


@pytest.mark.parametrize(
    ("values", "field"),
    [
        ({"orders_channel": None}, "orders_channel"),
        ({"commissions_rates": []}, "commissions_rates"),
        ({"commissions_rates": ["Ana = five"]}, "commissions_rates"),
        ({"commissions_rates": ["Ana = 5", "ana = 6"]}, "commissions_rates"),
        ({"commissions_rebates": ["Acme = 100"]}, "commissions_rebates"),
        ({"commissions_rebates": ["Acme = 100: 2,"]}, "commissions_rebates"),
    ],
)
def test_wrong_settings_say_which(values, field):
    with pytest.raises(InvalidSettings) as caught:
        parse(SETTINGS.model_dump() | values)
    assert field in caught.value.fields


def test_accepts_the_forms_of_the_page():
    good = {
        "commissions_rates": ["Dana Ruiz = 5", "Everyone = 3.5 %"],
        "commissions_rebates": ["Acme, Inc. = 50000: 2, 100000: 3.5"],
    }
    rules = parse(SETTINGS.model_dump() | good).commissions_rules
    assert len(commissions.read_rebates(rules.rebates)["acme, inc."]) == 2
