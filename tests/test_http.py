import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from salesforce_fde.config import ConfigError
from salesforce_fde.http import JwtVerifier, RemoteSettings, build_app

URL = "https://crm.example.com/mcp"
ISSUER = "https://login.example.com/pool"
SETTINGS = RemoteSettings(
    resource_url=URL,
    issuer=ISSUER,
    jwks_url=f"{ISSUER}/.well-known/jwks.json",
    scope="crm/read",
    allowed_clients=frozenset({"assistant"}),
)
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Keys(jwt.PyJWKClient):
    def fetch_data(self):
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
        return {"keys": [{**public, "kid": "k1", "use": "sig", "alg": "RS256"}]}


class Salesforce:
    def __init__(self):
        self.queries = []

    def query(self, soql):
        self.queries.append(soql)
        yield {"Id": "001000000000001AAA", "Name": "Acme", "Owner": {"Name": "Ana"}}


def token(key=KEY, kid="k1", algorithm="RS256", **changes):
    claims = {
        "iss": ISSUER,
        "sub": "user-1",
        "client_id": "assistant",
        "token_use": "access",
        "scope": "openid crm/read",
        "exp": int(time.time()) + 300,
        **changes,
    }
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})


def search(bearer=None, host="crm.example.com", **headers):
    salesforce = Salesforce()
    app = build_app(
        lambda: salesforce, SETTINGS, verifier=JwtVerifier(SETTINGS, Keys(SETTINGS.jwks_url))
    )
    headers |= {"Accept": "application/json, text/event-stream", "Host": host}
    headers |= {"MCP-Protocol-Version": "2025-06-18"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "search_accounts", "arguments": {"name": "acme"}},
    }
    with TestClient(app, base_url="https://crm.example.com") as http:
        return http.post("/mcp", json=call, headers=headers), salesforce.queries


@pytest.mark.parametrize("changes", [{}, {"client_id": "other", "aud": URL}, {"aud": ["x", URL]}])
def test_a_valid_token_reaches_salesforce(changes):
    response, queries = search(token(**changes))
    assert response.status_code == 200
    assert response.json()["result"]["structuredContent"]["result"][0]["Name"] == "Acme"
    assert len(queries) == 1


@pytest.mark.parametrize(
    "bearer",
    [
        None,
        "not-a-token",
        token(key=OTHER_KEY),
        token(kid="unknown"),
        token(key="a-shared-secret-long-enough-for-hmac", algorithm="HS256"),
        token(key=None, algorithm="none"),
        token(exp=int(time.time()) - 60),
        token(exp=None),
        token(iss="https://login.example.com/other"),
        token(token_use="id"),
        token(client_id="other"),
        token(aud="https://elsewhere.example.com/mcp"),
    ],
    ids=[
        "missing",
        "garbage",
        "signed by someone else",
        "unknown key",
        "symmetric algorithm",
        "unsigned",
        "expired",
        "never expires",
        "another issuer",
        "id token",
        "another client",
        "another audience",
    ],
)
def test_without_a_valid_token_nothing_reaches_salesforce(bearer):
    response, queries = search(bearer)
    assert response.status_code == 401
    assert "resource_metadata=" in response.headers["WWW-Authenticate"]
    assert queries == []


def test_a_token_without_the_scope_is_refused():
    response, queries = search(token(scope="openid"))
    assert response.status_code == 403
    assert queries == []


def test_other_hosts_and_origins_are_refused():
    assert search(token(), host="evil.example.com")[0].status_code == 421
    assert search(token(), Origin="https://evil.example.com")[0].status_code == 403


def test_clients_can_discover_where_to_sign_in():
    app = build_app(Salesforce, SETTINGS, verifier=JwtVerifier(SETTINGS, Keys(SETTINGS.jwks_url)))
    with TestClient(app, base_url="https://crm.example.com") as http:
        body = http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert body["resource"] == URL
    assert body["authorization_servers"] == [ISSUER]
    assert body["scopes_supported"] == ["crm/read"]


ENV = {"MCP_RESOURCE_URL": URL, "MCP_ISSUER": ISSUER, "MCP_SCOPE": "crm/read"}


def test_settings_from_the_environment():
    settings = RemoteSettings.from_env({**ENV, "MCP_ALLOWED_CLIENTS": "assistant, "})
    assert settings == SETTINGS


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"MCP_ISSUER": ""}, "MCP_ISSUER"),
        ({"MCP_SCOPE": ""}, "MCP_SCOPE"),
        ({"MCP_ISSUER": "http://login.example.com"}, "https"),
        ({"MCP_JWKS_URL": "http://login.example.com/keys"}, "https"),
        ({"MCP_RESOURCE_URL": "https://crm.example.com"}, "path"),
    ],
)
def test_it_refuses_to_start_without_authentication(changes, message):
    with pytest.raises(ConfigError, match=message):
        RemoteSettings.from_env({**ENV, **changes})
