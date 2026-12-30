from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import pytest

from salesforce_fde.config import ConfigError
from salesforce_fde.slack import Slack, SlackError, clock, escape


def slack(answer, seen=None):
    def handle(request):
        if seen is not None:
            seen.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return Slack("hunter2", httpx.Client(transport=httpx.MockTransport(handle)))


def test_posts_with_the_token_in_the_header():
    seen = []
    answer = httpx.Response(200, json={"ok": True, "channel": "C1", "ts": "1.2"})
    assert slack(answer, seen).post("C1", "5 < 6 & rising") == ("C1", "1.2")
    assert seen[0].url == "https://slack.com/api/chat.postMessage"
    assert seen[0].headers["Authorization"] == "Bearer hunter2"
    body = parse_qs(seen[0].content.decode())
    assert (body["channel"], body["text"]) == (["C1"], ["5 < 6 & rising"])


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (httpx.Response(200, json={"ok": False, "error": "channel_not_found"}), "channel_not"),
        (httpx.Response(429, headers={"Retry-After": "30"}), "HTTP 429"),
        (httpx.ConnectTimeout("slow"), "ConnectTimeout"),
    ],
)
def test_a_refusal_is_an_error(answer, message):
    with pytest.raises(SlackError, match=message) as caught:
        slack(answer).post("C1", "hi")
    assert "hunter2" not in str(caught.value)


def test_finds_people_by_email():
    assert (
        slack(httpx.Response(200, json={"ok": True, "user": {"id": "U1"}})).user_id("a@b") == "U1"
    )
    missing = httpx.Response(200, json={"ok": False, "error": "users_not_found"})
    assert slack(missing).user_id("a@b") is None
    with pytest.raises(SlackError, match="invalid_auth"):
        slack(httpx.Response(200, json={"ok": False, "error": "invalid_auth"})).user_id("a@b")


def test_needs_a_token():
    with pytest.raises(ConfigError, match="SLACK_TOKEN"):
        Slack.from_env({})


def test_crm_text_cannot_notify_the_channel():
    assert escape("<!channel> R&D") == "&lt;!channel&gt; R&amp;D"


def test_time_has_a_fallback():
    moment = datetime(2026, 12, 29, 14, tzinfo=UTC)
    assert clock(moment) == f"<!date^{int(moment.timestamp())}^{{time}}|14:00 UTC>"
