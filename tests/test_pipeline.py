from datetime import date

import pytest

from salesforce_fde import pipeline
from salesforce_fde.config import ConfigError

TODAY = date(2026, 12, 28)


class Deals:
    def __init__(self, *deals):
        self.deals = deals
        self.queries = []

    def query(self, soql):
        self.queries.append(soql)
        yield from self.deals


def deal(**changes):
    healthy = {
        "Id": "006000000000001AAA",
        "Name": "Route planning",
        "Account": {"Name": "Northwind"},
        "Owner": {"Name": "Dana Ruiz"},
        "Amount": 1000,
        "CloseDate": "2027-01-15",
        "NextStep": "Send redlines",
        "LastActivityDate": "2026-12-22",
    }
    return {**healthy, **changes}


def problems(**changes):
    report = pipeline.review(Deals(deal(**changes)), today=TODAY)
    return report["deals"][0]["Problems"] if report["deals"] else []


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, []),
        ({"CloseDate": "2026-12-27"}, ["Close date passed 1 day ago"]),
        ({"CloseDate": "2026-12-28", "NextStep": None}, ["Closes today with no next step"]),
        ({"CloseDate": "2027-01-27", "NextStep": ""}, ["Closes in 30 days with no next step"]),
        ({"CloseDate": "2027-01-28", "NextStep": None}, []),
        ({"LastActivityDate": "2026-12-14"}, []),
        ({"LastActivityDate": "2026-12-13"}, ["No activity for 15 days"]),
        ({"LastActivityDate": None}, ["No activity on record"]),
        ({"Amount": None}, ["No amount"]),
        ({"Amount": 0}, []),
    ],
)
def test_each_rule_and_its_edge(changes, expected):
    assert problems(**changes) == expected


def test_reads_every_open_deal():
    client = Deals()
    pipeline.review(client, today=TODAY)
    assert "IsClosed = false" in client.queries[0]
    assert "LIMIT" not in client.queries[0]


def test_summary_says_how_many_it_left_out():
    client = Deals(*[deal(Id=str(n), Amount=n, LastActivityDate=None) for n in range(12)])
    text = pipeline.summary(pipeline.review(client, today=TODAY))
    assert text.startswith(
        "Pipeline on 2026-12-28: 12 of 12 open deals need attention, 66 in total."
    )
    assert text.endswith("And 2 more.")


def test_summary_of_a_healthy_pipeline():
    text = pipeline.summary(pipeline.review(Deals(deal()), today=TODAY))
    assert text == "Pipeline on 2026-12-28: 1 open, none need attention."


def test_rules_come_from_the_environment():
    assert pipeline.Rules.from_env({}) == pipeline.Rules(14, 30)
    assert pipeline.Rules.from_env({"WATCH_IDLE_DAYS": "7"}) == pipeline.Rules(7, 30)


@pytest.mark.parametrize("value", ["soon", "0", "-3"])
def test_bad_rules_are_rejected(value):
    with pytest.raises(ConfigError, match="WATCH_IDLE_DAYS"):
        pipeline.Rules.from_env({"WATCH_IDLE_DAYS": value})
