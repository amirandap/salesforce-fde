import boto3
import pytest

from evals.run import _FixedDate
from evals.sample_org import SampleOrg
from salesforce_fde import crm
from salesforce_fde.deliveries import Deliveries
from salesforce_fde.jobs import Jobs, brief_text
from salesforce_fde.operating import Operating
from salesforce_fde.slack import SlackError

NORTHWIND = "00U000000000001AAA"
SETTINGS = Operating(
    summary_enabled=True,
    summary_channel="C0SUMMARY1",
    renewals_enabled=True,
    renewals_channel="C0RENEWAL1",
    briefs_enabled=True,
    briefs_channel="C0BRIEFS01",
)


class Slack:
    def __init__(self, **people):
        self.people = people
        self.posts = []

    def user_id(self, email):
        return self.people.get(email.split("@")[0].replace(".", "_"))

    def post(self, channel, text):
        self.posts.append((channel, text))


@pytest.fixture
def slack():
    return Slack(dana_ruiz="U-DANA")


@pytest.fixture
def queued():
    return []


@pytest.fixture
def deliveries(aws):
    return Deliveries(boto3.resource("dynamodb").Table("deliveries"))


@pytest.fixture
def jobs(monkeypatch, slack, queued, deliveries):
    monkeypatch.setattr(crm, "date", _FixedDate)
    return Jobs(SampleOrg(), slack, SETTINGS, lambda *sent: queued.append(sent), deliveries)


def find(at, every=15):
    return {"job": "find_meetings", "scheduled_at": at, "every_minutes": every}


def summary(at):
    return {"job": "pipeline_summary", "scheduled_at": at}


def test_the_summary_goes_to_its_channel(jobs, slack):
    jobs.run(summary("2026-12-28T13:00:00Z"))
    [(channel, text)] = slack.posts
    assert channel == "C0SUMMARY1"
    assert text.startswith("Pipeline on 2026-12-28: 3 of 5 open deals need attention")


def test_the_summary_runs_once_a_week_at_the_chosen_local_hour(jobs, slack):
    for day in range(28, 32):
        for hour in range(24):
            jobs.run(summary(f"2026-12-{day}T{hour:02}:00:00Z"))
    assert len(slack.posts) == 1


def test_the_renewals_go_to_their_channel_once_a_week(jobs, slack):
    for day in range(28, 32):
        for hour in range(24):
            jobs.run({"job": "renewal_radar", "scheduled_at": f"2026-12-{day}T{hour:02}:00:00Z"})
    [(channel, text)] = slack.posts
    assert channel == "C0RENEWAL1"
    assert text.startswith("Renewals on 2026-12-28: 3 of 4 that end in the next 90 days are at")
    assert "Harbor &amp; Pine Hotels (contract 00000102, ends in 48 days, Marcus Lee)" in text


def test_both_weekly_reports_are_sent_on_the_same_day(jobs, slack):
    jobs.run(summary("2026-12-28T13:00:00Z"))
    jobs.run({"job": "renewal_radar", "scheduled_at": "2026-12-28T13:00:00Z"})
    assert [channel for channel, _ in slack.posts] == ["C0SUMMARY1", "C0RENEWAL1"]


def test_nothing_runs_while_it_is_turned_off(slack, queued, deliveries):
    jobs = Jobs(SampleOrg(), slack, Operating(), lambda *sent: queued.append(sent), deliveries)
    jobs.run(summary("2026-12-28T13:00:00Z"))
    jobs.run({"job": "renewal_radar", "scheduled_at": "2026-12-28T13:00:00Z"})
    jobs.run(find("2026-12-29T13:00:00Z"))
    jobs.run({"job": "meeting_brief", "event_id": NORTHWIND})
    assert slack.posts == queued == []


def test_queues_one_brief_per_meeting(jobs, queued, slack):
    jobs.run(find("2026-12-29T13:00:00Z"))
    assert queued == [({"job": "meeting_brief", "event_id": NORTHWIND}, NORTHWIND)]
    assert slack.posts == []


def test_consecutive_runs_find_each_meeting_once(jobs, queued):
    for hour in range(24):
        for minute in (0, 15, 30, 45):
            jobs.run(find(f"2026-12-29T{hour:02}:{minute:02}:00Z"))
    assert [group for _, group in queued] == [NORTHWIND, "00U000000000003AAA"]


def test_the_brief_goes_to_whoever_owns_the_meeting(jobs, slack):
    jobs.run({"job": "meeting_brief", "event_id": NORTHWIND})
    [(channel, text)] = slack.posts
    assert channel == "U-DANA"
    assert "*Northwind Freight* at <!date^" in text
    assert "• Elena Voss, VP Operations" in text
    assert text.index("Send revised pricing, due 2026-12-30") < text.index("Confirm depot list")
    assert "Book review room" not in text


def test_an_owner_without_slack_gets_it_through_the_channel(jobs, slack):
    jobs.run({"job": "meeting_brief", "event_id": "00U000000000003AAA"})
    [(channel, text)] = slack.posts
    assert channel == "C0BRIEFS01"
    assert text.startswith("For Marcus Lee\n*Harbor &amp; Pine Hotels*")
    assert "◦ Closes in 3 days with no next step" in text


def test_a_retry_does_not_repeat_a_brief(jobs, slack):
    for _ in range(3):
        jobs.run({"job": "meeting_brief", "event_id": NORTHWIND})
    assert len(slack.posts) == 1


@pytest.mark.parametrize(("refused", "sent"), [(True, 1), (False, 0)])
def test_only_a_clear_refusal_is_tried_again(jobs, slack, monkeypatch, refused, sent):
    def fail(channel, text):
        raise SlackError("chat.postMessage", "x", refused)

    with monkeypatch.context() as broken, pytest.raises(SlackError):
        broken.setattr(slack, "post", fail)
        jobs.run({"job": "meeting_brief", "event_id": NORTHWIND})
    jobs.run({"job": "meeting_brief", "event_id": NORTHWIND})
    assert len(slack.posts) == sent


def test_a_cancelled_meeting_is_skipped(jobs, slack):
    jobs.run({"job": "meeting_brief", "event_id": "00U000000000099AAA"})
    assert slack.posts == []


def test_unknown_jobs_fail(jobs):
    with pytest.raises(ValueError, match="Unknown job: delete_everything"):
        jobs.run({"job": "delete_everything"})


def test_an_empty_account_still_reads_well():
    meeting = {"StartDateTime": "2026-12-29T14:00:00.000+0000", "Subject": None}
    account = {"Name": "Acme", "Industry": None, "Type": None, "LastActivityDate": None}
    contacts = [{"Name": f"Person {n}", "Title": None} for n in range(12)]
    text = brief_text(meeting, {"account": account, "contacts": contacts, "deals": [], "tasks": []})
    assert "(no subject)\nno activity on record" in text
    assert "• Person 9\nAnd 2 more." in text
    assert text.endswith("*Open deals*: none\n\n*Open tasks*: none")
