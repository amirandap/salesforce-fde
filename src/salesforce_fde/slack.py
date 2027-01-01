"""What this project asks of Slack: find a person, post, update, and prove a click is real."""

import hashlib
import hmac
import json
import re
import time
from collections.abc import Mapping
from datetime import datetime

import httpx

from .config import ConfigError


class SlackError(Exception):
    """`refused` means Slack answered no. Otherwise the message may have arrived."""

    def __init__(self, method: str, code: str, refused: bool = True):
        super().__init__(f"Slack {method} failed: {code}")
        self.code = code
        self.refused = refused


class Slack:
    def __init__(self, token: str, http: httpx.Client):
        self._token = token
        self._http = http

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Slack":
        if not env.get("SLACK_TOKEN"):
            raise ConfigError("Missing environment variables: SLACK_TOKEN")
        return cls(env["SLACK_TOKEN"], httpx.Client(timeout=10))

    def post(
        self, channel: str, text: str, blocks: list[dict] | None = None, thread: str = ""
    ) -> tuple[str, str]:
        """`channel` is a channel id, or a user id to write to one person.

        Returns what `update` needs to change the message later.
        """
        extra = {"blocks": json.dumps(blocks)} if blocks else {}
        if thread:
            extra["thread_ts"] = thread
        sent = self._call(
            "chat.postMessage", channel=channel, text=text, unfurl_links="false", **extra
        )
        return sent["channel"], sent["ts"]

    def update(self, channel: str, ts: str, text: str) -> None:
        """Replace a message, buttons included."""
        self._call("chat.update", channel=channel, ts=ts, text=text, blocks="[]")

    def name(self, user: str) -> str:
        found = self._call("users.info", user=user)["user"]
        return found.get("real_name") or user

    def user_id(self, email: str) -> str | None:
        try:
            return self._call("users.lookupByEmail", email=email)["user"]["id"]
        except SlackError as error:
            if error.code == "users_not_found":
                return None
            raise

    def _call(self, method: str, **values: str) -> dict:
        try:
            response = self._http.post(
                f"https://slack.com/api/{method}",
                data=values,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except httpx.HTTPError as error:
            refused = isinstance(error, httpx.ConnectError | httpx.ConnectTimeout)
            raise SlackError(method, type(error).__name__, refused) from error
        if response.status_code != 200:
            status = response.status_code
            raise SlackError(method, f"HTTP {status}", refused=status < 500)
        # Slack answers 200 even when it refuses.
        body = response.json()
        if not body.get("ok"):
            raise SlackError(method, body.get("error", "unknown"))
        return body


def escape(text: str) -> str:
    """Text from the CRM must not become a link or notify a whole channel."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def clock(moment: datetime) -> str:
    """The time of day, shown to each reader in their own time zone."""
    return f"<!date^{int(moment.timestamp())}^{{time}}|{moment:%H:%M %Z}>"


def is_from_slack(secret: str, headers: Mapping[str, str], body: str) -> bool:
    """Check the signature, and that the request is recent enough not to be a replay."""
    sent_at = headers.get("x-slack-request-timestamp", "")
    if not sent_at.isdecimal() or abs(time.time() - int(sent_at)) > 300:
        return False
    signed = hmac.new(secret.encode(), f"v0:{sent_at}:{body}".encode(), hashlib.sha256)
    received = headers.get("x-slack-signature", "")
    return hmac.compare_digest(f"v0={signed.hexdigest()}".encode(), received.encode())


def read_question(sent: dict) -> dict | None:
    """The job for a mention or a direct message, or None for anything else that happened."""
    event = sent.get("event", {})
    direct = event.get("type") == "message" and event.get("channel_type") == "im"
    if sent.get("type") != "event_callback" or not (direct or event.get("type") == "app_mention"):
        return None
    # Its own messages arrive too, and edits and deletions have a subtype.
    if event.get("bot_id") or event.get("subtype") or not event.get("user"):
        return None
    text = _MENTION.sub("", event.get("text", "")).strip()
    if not text:
        return None
    return {
        "job": "question",
        "event": sent["event_id"],
        "channel": event["channel"],
        "user": event["user"],
        "thread": event.get("thread_ts") or event["ts"],
        "text": text,
    }


_MENTION = re.compile(r"<@[A-Z0-9]+>")
