from collections.abc import Callable, Iterator

import httpx

from . import telemetry
from .auth import Token, fetch_token
from .config import Settings


class SalesforceError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class SalesforceClient:
    """Logs in on the first call and again whenever Salesforce expires the session."""

    def __init__(self, login: Callable[[], Token], http: httpx.Client, api_version: str = "66.0"):
        self._login = login
        self._token: Token | None = None
        self._http = http
        self._api_version = api_version

    @classmethod
    def from_settings(cls, load: Callable[[], Settings], seconds: float = 20) -> "SalesforceClient":
        """`load` runs again on every login, so a rotated secret is picked up without a restart."""
        http = httpx.Client(timeout=seconds)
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

    def update(self, table: str, record_id: str, values: dict) -> None:
        path = f"/services/data/v{self._api_version}/sobjects/{table}/{record_id}"
        self._call("PATCH", path, json=values)

    def create(self, table: str, values: dict) -> None:
        self._call("POST", f"/services/data/v{self._api_version}/sobjects/{table}/", json=values)

    def _get(self, path: str, params: dict | None) -> dict:
        return self._call("GET", path, params=params).json()

    def _call(self, method: str, path: str, **content) -> httpx.Response:
        response = self._send(self._token or self._renew(), method, path, **content)
        if response.status_code == 401:
            response = self._send(self._renew(), method, path, **content)
        if not response.is_success:
            message = f"{response.status_code}: {response.text[:300]}"
            raise SalesforceError(message, response.status_code)
        return response

    def _renew(self) -> Token:
        self._token = self._login()
        return self._token

    def _send(self, token: Token, method: str, path: str, **content) -> httpx.Response:
        with telemetry.timed("salesforce"):
            return self._http.request(
                method,
                f"{token.instance_url}{path}",
                headers={"Authorization": f"Bearer {token.access_token}"},
                **content,
            )
