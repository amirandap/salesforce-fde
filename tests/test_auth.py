from urllib.parse import parse_qs

import httpx
import pytest

from salesforce_fde.auth import AuthError, fetch_token
from salesforce_fde.config import Settings

SETTINGS = Settings("https://acme.my.salesforce.com", "id", "s3cret")


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_requests_client_credentials_token():
    def handler(request):
        assert request.url.path == "/services/oauth2/token"
        assert parse_qs(request.content.decode())["grant_type"] == ["client_credentials"]
        return httpx.Response(200, json={"access_token": "abc", "instance_url": SETTINGS.domain})

    token = fetch_token(SETTINGS, client(handler))
    assert token.access_token == "abc"
    assert "abc" not in repr(token)


def test_reports_the_salesforce_reason():
    def handler(request):
        return httpx.Response(400, json={"error_description": "no client credentials user enabled"})

    with pytest.raises(AuthError, match="no client credentials user enabled"):
        fetch_token(SETTINGS, client(handler))
