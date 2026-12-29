import pytest

from evals.run import _FixedDate
from evals.sample_org import SampleOrg
from salesforce_fde import crm
from salesforce_fde.jobs import Jobs, brief_text

NORTHWIND = "00U000000000001AAA"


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
def jobs(monkeypatch, slack, queued):
    monkeypatch.setattr(crm, "date", _FixedDate)
    return Jobs(SampleOrg(), slack, "C-SALES", lambda *sent: queued.append(sent))


def find(at, ahead=60, every=15):
    return {
        "job": "find_meetings",
        "scheduled_at": at,
        "minutes_ahead": ahead,
        "every_minutes": every,
    }


def test_monday_summary_goes_to_the_channel(jobs, slack):
    jobs.run({"job": "pipeline_summary", "scheduled_at": "2026-12-28T13:00:00Z"})
    [(channel, text)] = slack.posts
    assert channel == "C-SALES"
    assert text.startswith("Pipeline on 2026-12-28: 3 of 5 open deals need attention")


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
    assert channel == "C-SALES"
    assert text.startswith("For Marcus Lee\n*Harbor &amp; Pine Hotels*")
    assert "◦ Closes in 3 days with no next step" in text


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
