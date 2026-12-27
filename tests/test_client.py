import httpx
import pytest

from salesforce_fde.auth import Token
from salesforce_fde.client import SalesforceClient, SalesforceError

TOKEN = Token("abc", "https://acme.my.salesforce.com")


def make_client(handler):
    return SalesforceClient(TOKEN, httpx.Client(transport=httpx.MockTransport(handler)))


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
