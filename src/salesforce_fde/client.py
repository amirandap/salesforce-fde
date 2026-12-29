from collections.abc import Callable, Iterator

import httpx

from .auth import Token, fetch_token
from .config import Settings


class SalesforceError(Exception):
    pass


class SalesforceClient:
    """Logs in on the first call and again whenever Salesforce expires the session."""

    def __init__(self, login: Callable[[], Token], http: httpx.Client, api_version: str = "66.0"):
        self._login = login
        self._token: Token | None = None
        self._http = http
        self._api_version = api_version

    @classmethod
    def from_settings(cls, load: Callable[[], Settings]) -> "SalesforceClient":
        """`load` runs again on every login, so a rotated secret is picked up without a restart."""
        http = httpx.Client(timeout=20)
        return cls(lambda: fetch_token(load(), http), http, load().api_version)

    def query(self, soql: str) -> Iterator[dict]:
        """Run a SOQL query and yield every record, following pagination."""
        path = f"/services/data/v{self._api_version}/query"
        params: dict | None = {"q": soql}
        while path:
            body = self._get(path, params)
            yield from body["records"]
            path = body.get("nextRecordsUrl")
            params = None  # the next-page URL already carries the cursor

    def _get(self, path: str, params: dict | None) -> dict:
        response = self._send(self._token or self._renew(), path, params)
        if response.status_code == 401:
            response = self._send(self._renew(), path, params)
        if response.status_code != 200:
            raise SalesforceError(f"{response.status_code}: {response.text[:300]}")
        return response.json()

    def _renew(self) -> Token:
        self._token = self._login()
        return self._token

    def _send(self, token: Token, path: str, params: dict | None) -> httpx.Response:
        return self._http.get(
            f"{token.instance_url}{path}",
            params=params,
            headers={"Authorization": f"Bearer {token.access_token}"},
        )
