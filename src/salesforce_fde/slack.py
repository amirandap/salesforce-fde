"""The two things this project asks of Slack: find a person and post a message."""

from collections.abc import Mapping
from datetime import datetime

import httpx

from .config import ConfigError


class SlackError(Exception):
    def __init__(self, method: str, code: str):
        super().__init__(f"Slack {method} failed: {code}")
        self.code = code


class Slack:
    def __init__(self, token: str, http: httpx.Client):
        self._token = token
        self._http = http

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Slack":
        if not env.get("SLACK_TOKEN"):
            raise ConfigError("Missing environment variables: SLACK_TOKEN")
        return cls(env["SLACK_TOKEN"], httpx.Client(timeout=10))

    def post(self, channel: str, text: str) -> None:
        """`channel` is a channel id, or a user id to write to one person."""
        self._call("chat.postMessage", channel=channel, text=text, unfurl_links="false")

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
            raise SlackError(method, type(error).__name__) from error
        if response.status_code != 200:
            raise SlackError(method, f"HTTP {response.status_code}")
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
