from collections.abc import Iterator

import httpx

from .auth import Token


class SalesforceError(Exception):
    pass


class SalesforceClient:
    def __init__(self, token: Token, http: httpx.Client, api_version: str = "66.0"):
        self._token = token
        self._http = http
        self._api_version = api_version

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
        response = self._http.get(
            f"{self._token.instance_url}{path}",
            params=params,
            headers={"Authorization": f"Bearer {self._token.access_token}"},
        )
        if response.status_code != 200:
            raise SalesforceError(f"{response.status_code}: {response.text[:300]}")
        return response.json()
