from datetime import date
from decimal import Decimal

import boto3
import httpx
import pytest

from evals.sample_org import SampleOrg
from salesforce_fde import billing
from salesforce_fde.billing import Rules, Stripe, StripeError, Subscription, check
from salesforce_fde.config import ConfigError
from salesforce_fde.deliveries import Deliveries
from salesforce_fde.jobs import Jobs
from salesforce_fde.operating import InvalidSettings, Operating, parse
from salesforce_fde.slack import SlackError

WON = "006000000000002AAA"  # Northwind driver app, 32,000, closed 2026-11-20
TODAY = date(2026, 12, 28)
SETTINGS = Operating(billing_enabled=True, billing_channel="C0BILLING1", billing_hour=8)


def deal(**more):
    return {"Id": WON, "Name": "App", "Amount": 1200, "CloseDate": "2026-12-01", **more}


def paid(**more):
    return Subscription(
        **{"id": "sub_1", "deal_id": WON[:15], "yearly": Decimal(1200), "currency": "USD"}
        | {"status": "active"}
        | more
    )


@pytest.mark.parametrize(
    ("subscriptions", "what"),
    [
        ([paid()], None),
        ([paid(yearly=Decimal(1190))], None),  # within 1%
        ([paid(yearly=Decimal(600)), paid(yearly=Decimal(600))], None),
        ([paid(yearly=Decimal(1000))], "sold at 1,200.00 USD a year, billed at 1,000.00"),
        ([paid(status="canceled")], "its subscription is canceled"),
        ([paid(status="canceled"), paid()], None),
        ([], "nobody is billing it"),
        ([paid(currency="EUR")], "it is billed in EUR, not USD"),
        ([paid(currency="GBP"), paid(currency="EUR")], "it is billed in EUR and GBP, not USD"),
        ([paid(yearly=None)], "its price depends on usage or tiers, compare it by hand"),
        (
            [paid(discounted=True)],
            "it has a discount in Stripe, check that it was part of the deal",
        ),
    ],
)
def test_what_counts_as_a_gap(subscriptions, what):
    assert check(deal(), subscriptions, Rules(), TODAY) == what


def test_billing_has_some_days_to_start():
    assert check(deal(CloseDate="2026-12-21"), [], Rules(), TODAY) is None
    assert check(deal(CloseDate="2026-12-20"), [], Rules(), TODAY) == "nobody is billing it"


def test_a_deal_without_amount_is_said_and_not_compared():
    assert "no amount" in check(deal(Amount=None), [paid()], Rules(), TODAY)


def row(amount=10000, quantity=1, every="month", count=1, currency="usd", **more):
    price = {"unit_amount": amount, "recurring": {"interval": every, "interval_count": count}}
    return {
        "id": "sub_1",
        "currency": currency,
        "status": "active",
        "metadata": {"opportunity_id": WON},
        "items": {"data": [{"quantity": quantity, "price": price}]},
    } | more


def stripe(*pages, seen=None):
    answers = iter(pages)

    def answer(request):
        if seen is not None:
            seen.append(request)
        found = next(answers)
        return found if isinstance(found, httpx.Response) else httpx.Response(200, json=found)

    return Stripe("rk_test_1", httpx.Client(transport=httpx.MockTransport(answer)))


def one(**more):
    [found] = stripe({"data": [row(**more)], "has_more": False}).subscriptions()
    return found


@pytest.mark.parametrize(
    ("given", "yearly"),
    [
        ({}, 1200),
        ({"quantity": 3}, 3600),
        ({"every": "year", "amount": 120000}, 1200),
        ({"count": 3}, 400),
        ({"currency": "jpy", "amount": 500}, 6000),
        ({"currency": "kwd", "amount": 5000}, 60),
        ({"every": "week"}, None),
        ({"amount": None}, None),
        ({"quantity": None}, None),
    ],
)
def test_turns_a_subscription_into_a_yearly_amount(given, yearly):
    assert one(**given).yearly == yearly


def test_what_is_not_all_there_has_no_yearly_amount():
    items = row()["items"]
    assert one(items={**items, "has_more": True}).yearly is None
    metered = {"quantity": None, "price": {"unit_amount": None, "recurring": {"interval": "month"}}}
    assert one(items={"data": [*items["data"], metered]}).yearly is None


def test_finds_a_discount_wherever_it_is():
    item = row()["items"]["data"][0]
    assert one(discounts=["di_1"]).discounted
    assert one(discount={"id": "di_1"}).discounted
    assert one(items={"data": [{**item, "discounts": ["di_1"]}]}).discounted
    assert not one(discounts=[]).discounted


def test_reads_every_page_and_only_reads():
    seen = []
    first = {"data": [row() | {"id": "sub_a"}], "has_more": True}
    client = stripe(first, {"data": [row() | {"id": "sub_b"}], "has_more": False}, seen=seen)
    assert [found.id for found in client.subscriptions()] == ["sub_a", "sub_b"]
    assert [request.method for request in seen] == ["GET", "GET"]
    assert seen[1].url.params["starting_after"] == "sub_a"


def test_an_error_does_not_carry_what_stripe_wrote():
    with pytest.raises(StripeError) as caught:
        stripe(httpx.Response(401, text="Invalid key rk_test_1")).subscriptions()
    assert "rk_test" not in str(caught.value)


@pytest.mark.parametrize("key", ["", "sk_live_1"])
def test_a_key_that_can_charge_is_refused(key):
    with pytest.raises(ConfigError) as caught:
        Stripe.from_env({"STRIPE_KEY": key})
    assert "sk_live_1" not in str(caught.value)


class Slack:
    def __init__(self):
        self.posts = []
        self.fails = None

    def post(self, channel, text):
        if error := self.fails:
            self.fails = None
            raise error
        self.posts.append((channel, text))


class Billed:
    def __init__(self):
        self.found = []

    def subscriptions(self):
        if isinstance(self.found, Exception):
            raise self.found
        return self.found


class World:
    def __init__(self):
        self.slack, self.stripe = Slack(), Billed()
        self.deliveries = Deliveries(boto3.resource("dynamodb").Table("deliveries"))

    def check(self, day, hour=13, settings=SETTINGS, **more):  # 13 UTC is 8 in New York
        jobs = Jobs(
            SampleOrg(), self.slack, settings, None, self.deliveries, stripe=self.stripe, **more
        )
        jobs.run({"job": "billing_check", "scheduled_at": f"2026-12-{day}T{hour:02}:00:00Z"})


@pytest.fixture
def world(aws):
    return World()


def test_tells_a_gap_once_and_at_its_hour(world):
    for day in (28, 29):
        for hour in range(24):
            world.check(day, hour)
    [(channel, text)] = world.slack.posts
    assert channel == "C0BILLING1"
    assert "Northwind driver app (Northwind Freight, Dana Ruiz, closed 2026-11-20)" in text
    assert "nobody is billing it" in text


def test_tells_it_again_when_it_changes_or_comes_back(world):
    world.check(28)
    world.stripe.found = [paid(yearly=Decimal(30000))]
    world.check(29)
    assert "billed at 30,000.00" in world.slack.posts[1][1]
    world.stripe.found = [paid(yearly=Decimal(32000))]
    world.check(30)
    assert len(world.slack.posts) == 2
    world.stripe.found = []
    world.check(31)
    assert "nobody is billing it" in world.slack.posts[2][1]


@pytest.mark.parametrize("refused", [True, False])
def test_what_slack_did_not_take_is_told_later(world, refused):
    world.slack.fails = SlackError("chat.postMessage", "timeout", refused=refused)
    with pytest.raises(SlackError):
        world.check(28)
    world.check(28)  # the queue tries again
    assert len(world.slack.posts) == int(refused)
    world.check(29)
    assert len(world.slack.posts) == 1


def test_what_does_not_fit_goes_the_next_day(world, monkeypatch):
    deals = [deal(Id=f"00600000000010{n}AAA", Account="Acme", Owner="Ana") for n in range(3)]
    monkeypatch.setattr(billing.crm, "list_won_deals", lambda *_: deals)
    monkeypatch.setattr(billing, "MOST", 2)
    world.check(28)
    world.check(29)
    world.check(30)
    first, second = (text for _, text in world.slack.posts)
    assert first.startswith("3 signed deals do not") and "And 1 more" in first
    assert second.startswith("1 signed deal does not") and "more" not in second


def test_off_means_off_and_on_without_stripe_is_an_error(world):
    world.check(28, settings=Operating())
    assert world.slack.posts == []
    world.stripe = None
    with pytest.raises(ConfigError, match="Terraform"):
        world.check(28)


def test_the_weekly_summary_counts_them_and_survives_stripe(world):
    chosen = SETTINGS.model_copy(update={"summary_enabled": True, "summary_channel": "C0SUMMARY1"})
    for day, found in ((21, []), (28, StripeError("HTTP 500"))):
        world.stripe.found = found
        jobs = Jobs(SampleOrg(), world.slack, chosen, None, world.deliveries, stripe=world.stripe)
        jobs.run({"job": "pipeline_summary", "scheduled_at": f"2026-12-{day}T13:00:00Z"})
    first, second = (text for _, text in world.slack.posts)
    assert first.endswith("Signed deals that do not match what Stripe bills: 1.")
    assert second.startswith("Pipeline on") and second.endswith("could not be checked.")


@pytest.mark.parametrize(
    ("values", "field"),
    [
        ({"billing_enabled": True}, "billing_channel"),
        ({"billing_currency": "dollars"}, "billing_currency"),
        ({"billing_tolerance": 50}, "billing_tolerance"),
    ],
)
def test_wrong_settings_say_which(values, field):
    with pytest.raises(InvalidSettings) as caught:
        parse(values)
    assert field in caught.value.fields
