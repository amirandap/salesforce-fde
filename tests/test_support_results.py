import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
import pytest

from evals.sample_org import SampleOrg
from salesforce_fde.aws import model_cost
from salesforce_fde.case_triage import proposal_id
from salesforce_fde.deliveries import Deliveries
from salesforce_fde.jobs import Jobs
from salesforce_fde.operating import InvalidSettings, Operating, parse
from salesforce_fde.support_results import APPROVED, NONE, Rules, measure, period, summary

START = datetime(2026, 12, 14, tzinfo=UTC)
END = START + timedelta(days=7)
DRAFT = "Triage x. Topic: Billing.\n\nDraft of a reply, not sent:\nIt is on page 2."


def at(hours):
    return (START + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


class Desk(SampleOrg):
    """Only the cases that a test adds."""

    def __init__(self):
        super().__init__()
        for table in ("Case", "CaseComment", "CaseHistory", "EmailMessage"):
            self._db.execute(f'DELETE FROM "{table}"')
        self.decided = {}
        self.count = 0

    def _add(self, table, **row):
        self.count += 1
        row = {"Id": f"{self.count:015}AAA", **row}
        names = ", ".join(f'"{name}"' for name in row)
        marks = ", ".join("?" for _ in row)
        self._db.execute(f'INSERT INTO "{table}" ({names}) VALUES ({marks})', [*row.values()])
        return row["Id"]

    def case(self, opened=0, closed=None, contact=None, status=None, draft=True, reopened=False):
        case = self._add(
            "Case",
            CreatedDate=at(opened),
            ClosedDate=None if closed is None else at(closed),
            ContactId=contact,
        )
        self.change(case, "New", "Working")
        if reopened:
            self.change(case, "Closed", "Working")
        if status:
            comment = DRAFT if draft else "Triage x. Topic: Billing.\nNo draft"
            self.decided[proposal_id(case)] = {
                "status": status,
                "proposal": {"reason": "Billing: “the rate”", "case": {"comment": comment}},
            }
        return case

    def change(self, case, old, new):
        self._add("CaseHistory", CaseId=case, Field="Status", OldValue=old, NewValue=new)

    def email(self, case, hours, incoming=False, status="3"):
        when = at(hours)
        self._add("EmailMessage", ParentId=case, MessageDate=when, Incoming=incoming, Status=status)

    def comment(self, case, hours, public=True, by="Standard"):
        who = {"CreatedBy.UserType": by}
        self._add("CaseComment", ParentId=case, CreatedDate=at(hours), IsPublished=public, **who)

    def measure(self, cost=1.5, rules=Rules()):  # noqa: B008
        return measure(self, lambda key: self.decided.get(key, {}), cost, rules, START, END)

    def group(self, name=NONE):
        return next(group for group in self.measure().groups if group.name == name)


def test_waits_a_week_before_counting():
    new_york = ZoneInfo("America/New_York")
    start, end = period(datetime(2026, 12, 28, 8, tzinfo=new_york))
    assert (start.isoformat(), end.isoformat()) == (
        "2026-12-14T00:00:00-05:00",
        "2026-12-21T00:00:00-05:00",
    )


@pytest.mark.parametrize(
    ("status", "draft", "group"),
    [
        ("applied", True, "Draft approved"),
        ("rejected", True, "Draft rejected"),
        ("expired", True, "Draft not used"),
        ("failed", True, "Draft not used"),
        ("applied", False, "No draft"),
        (None, True, "No draft"),
    ],
)
def test_each_case_is_in_one_group(status, draft, group):
    desk = Desk()
    desk.case(status=status, draft=draft)
    assert {one.name: one.cases for one in desk.measure().groups if one.cases} == {group: 1}


def test_only_the_cases_of_the_week():
    desk = Desk()
    desk.case(opened=-1)
    desk.case(opened=0)
    desk.case(opened=7 * 24)
    assert desk.group().cases == 1


def test_the_first_answer_is_one_that_the_customer_got():
    desk = Desk()
    case = desk.case()
    desk.email(case, 1, incoming=True)
    desk.email(case, 1, status="5")  # a draft
    desk.comment(case, 1, public=False)
    desk.comment(case, 1, by="CspLitePortal")  # the customer
    assert desk.group().first_answer_hours is None
    desk.email(case, 6)
    desk.comment(case, 4)
    assert desk.group().first_answer_hours == 4
    desk.email(desk.case(opened=10), 20)
    desk.case()
    assert (desk.group().first_answer_hours, desk.group().answered) == (7, 2)


def test_opened_again_even_if_it_is_still_open():
    desk = Desk()
    desk.case(reopened=True)
    desk.case(closed=5)
    desk.case()
    group = desk.group()
    assert (group.cases, group.closed, group.reopened) == (3, 2, 1)


def test_without_history_it_does_not_say_zero():
    desk = Desk()
    desk.case(closed=5)
    desk._db.execute('DELETE FROM "CaseHistory"')
    results = desk.measure(rules=Rules(case_cost=10))
    assert all(group.reopened is None for group in results.groups if group.cases)
    assert results.saved_at_most is None
    assert "Turn on field history" in summary(results)


@pytest.mark.parametrize(("hours", "back"), [(5, 0), (20, 1), (82, 1), (83, 0)])
def test_the_same_contact_back_after_it_was_closed(hours, back):
    desk = Desk()
    desk.case(closed=10, contact="003000000000001AAA")
    desk.case(opened=hours, contact="003000000000001AAA")
    desk.case(opened=20, contact="003000000000002AAA")
    assert desk.group().came_back == back


def test_someone_without_contact_never_comes_back():
    desk = Desk()
    desk.case(closed=10)
    desk.case(opened=12)
    assert desk.group().came_back == 0


def many(count=10, **more):
    desk = Desk()
    for _ in range(count):
        desk.case(opened=10, closed=15, status="applied", **more)
        desk.case(opened=10, closed=15)
    return desk


def test_savings_need_a_cost_and_enough_cases():
    rules = Rules(case_cost=10, minimum=10)
    assert many().measure(1.5, rules).saved_at_most == 98.5
    assert many().measure(200, rules).saved_at_most == 0
    for desk, cost, chosen, why in (
        (many(9), 1.5, rules, "9 cases with an approved draft and 9 without one"),
        (many(), 1.5, Rules(), "nobody wrote"),
        (many(), None, rules, "the cost of the model"),
    ):
        results = desk.measure(cost, chosen)
        assert results.saved_at_most is None
        assert "Savings: not shown" in summary(results) and why in summary(results)


def test_a_case_that_was_opened_again_saved_nothing():
    rules = Rules(case_cost=10, minimum=10)
    assert many(reopened=True).measure(0, rules).saved_at_most == 0


def test_the_message_says_how_many_and_what_it_does_not_prove():
    desk = many(2)
    desk.case(status="rejected")
    text = summary(desk.measure())
    assert text.startswith("Support from 2026-12-14 to 2026-12-20: 5 new cases.")
    assert "Draft approved: 2 cases, no first answer on record, 0 of 2 closed were opened" in text
    assert "Billing: 3 cases" in text and "Drafts: 2 approved, 1 rejected" in text
    assert text.index("- Billing") < text.index("- Not sorted")
    assert "Model: $1.50." in text and "does not prove" in text


def test_a_quiet_week_is_one_line():
    assert summary(Desk().measure()) == "Support from 2026-12-14 to 2026-12-20: 0 new cases."


class Slack:
    def __init__(self):
        self.posts = []

    def post(self, channel, text):
        self.posts.append((channel, text))


def test_posted_once_and_drawn_with_the_same_numbers(aws, monkeypatch, capsys):
    monkeypatch.setenv("METRICS_NAMESPACE", "test")
    chosen = Operating(results_enabled=True, results_channel="C0RESULTS1")
    desk, slack = many(2), Slack()
    jobs = Jobs(
        desk,
        slack,
        chosen,
        None,
        Deliveries(boto3.resource("dynamodb").Table("deliveries")),
        proposals=lambda key: desk.decided.get(key, {}),
        spent=lambda operation, start, end: 1.5,
    )
    for hour in (12, 13, 13):  # 13 UTC is 8 in New York
        jobs.run({"job": "support_results", "scheduled_at": f"2026-12-28T{hour}:00:00Z"})
    [(channel, text)] = slack.posts
    assert channel == "C0RESULTS1" and "Draft approved: 2 cases" in text
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    drawn = {line["group"]: line["cases"] for line in lines if "report" in line}
    assert drawn == {APPROVED: 2, "Draft rejected": 0, "Draft not used": 0, NONE: 2}


def test_the_cost_of_the_model_comes_from_its_metric(aws, monkeypatch):
    monkeypatch.delenv("METRICS_NAMESPACE", raising=False)
    assert model_cost("case_triage", START, END) is None
    monkeypatch.setenv("METRICS_NAMESPACE", "test")
    assert model_cost("case_triage", START, END) is None
    now = datetime.now(UTC)
    boto3.client("cloudwatch").put_metric_data(
        Namespace="test",
        MetricData=[
            {
                "MetricName": "cost_usd",
                "Dimensions": [{"Name": "operation", "Value": "model.case_triage"}],
                "Timestamp": now,
                "Value": value,
            }
            for value in (0.25, 0.5)
        ],
    )
    hour = timedelta(hours=1)
    assert model_cost("case_triage", now - hour, now + hour) == 0.75


@pytest.mark.parametrize(
    ("values", "field"),
    [
        ({"results_enabled": True}, "results_channel"),
        ({"results_minimum": 3}, "results_minimum"),
        ({"results_case_cost": 0}, "results_case_cost"),
    ],
)
def test_wrong_settings_say_which(values, field):
    with pytest.raises(InvalidSettings) as caught:
        parse(values)
    assert field in caught.value.fields
