import httpx
import pytest

from salesforce_fde.auth import Token
from salesforce_fde.client import SalesforceClient, SalesforceError
from salesforce_fde.config import Settings

TOKEN = Token("abc", "https://acme.my.salesforce.com")


def make_client(handler):
    return SalesforceClient(lambda: TOKEN, httpx.Client(transport=httpx.MockTransport(handler)))


def test_follows_pagination():
    def handler(request):
        assert request.headers["Authorization"] == "Bearer abc"
        if request.url.path.endswith("/query"):
            assert request.url.params["q"] == "SELECT Id FROM Account"
            next_url = "/services/data/v66.0/query/01g-2000"
            return httpx.Response(200, json={"records": [{"Id": "1"}], "nextRecordsUrl": next_url})
        return httpx.Response(200, json={"records": [{"Id": "2"}], "done": True})

    records = list(make_client(handler).query("SELECT Id FROM Account"))
    assert [r["Id"] for r in records] == ["1", "2"]


def test_raises_on_api_error():
    def handler(request):
        return httpx.Response(400, json=[{"errorCode": "MALFORMED_QUERY"}])

    with pytest.raises(SalesforceError, match="MALFORMED_QUERY"):
        list(make_client(handler).query("SELECT"))


def test_logs_in_again_when_the_session_expires():
    tokens = iter([Token("old", TOKEN.instance_url), Token("new", TOKEN.instance_url)])

    def handler(request):
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401, json=[{"errorCode": "INVALID_SESSION_ID"}])
        return httpx.Response(200, json={"records": [{"Id": "1"}]})

    client = SalesforceClient(
        lambda: next(tokens), httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert list(client.query("SELECT Id FROM Account")) == [{"Id": "1"}]


def test_does_not_retry_forever_on_401():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(401, json=[{"errorCode": "INVALID_SESSION_ID"}])

    with pytest.raises(SalesforceError, match="INVALID_SESSION_ID"):
        list(make_client(handler).query("SELECT Id FROM Account"))
    assert len(calls) == 2


def test_reads_the_credentials_again_on_every_login(monkeypatch):
    secrets = iter(["checked at start", "old", "rotated"])
    used = []

    def load():
        return Settings("https://acme.my.salesforce.com", "id", next(secrets))

    def fetch_token(settings, http):
        used.append(settings.client_secret)
        return TOKEN

    monkeypatch.setattr("salesforce_fde.client.fetch_token", fetch_token)
    client = SalesforceClient.from_settings(load)
    client._renew()
    client._renew()
    assert used == ["old", "rotated"]
