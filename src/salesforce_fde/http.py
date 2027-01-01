"""The same server over HTTPS. Every request needs a valid access token.

Works with any OpenID Connect issuer that signs its access tokens as JWTs, Cognito included.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import anyio.to_thread
import jwt
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from . import renewals
from .changes import Workflow
from .client import SalesforceClient
from .config import ConfigError
from .llm import Model
from .pipeline import Rules
from .server import WITH_MODEL, build_server

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RemoteSettings:
    resource_url: str
    issuer: str
    jwks_url: str
    scope: str
    allowed_clients: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "RemoteSettings":
        required = ("MCP_RESOURCE_URL", "MCP_ISSUER", "MCP_SCOPE")
        missing = [name for name in required if not env.get(name)]
        if missing:
            raise ConfigError(f"Missing environment variables: {', '.join(missing)}")
        issuer = env["MCP_ISSUER"]
        jwks_url = env.get("MCP_JWKS_URL") or f"{issuer.rstrip('/')}/.well-known/jwks.json"
        for name, url in (("MCP_ISSUER", issuer), ("MCP_JWKS_URL", jwks_url)):
            if not url.startswith("https://"):
                raise ConfigError(f"{name} must start with https://")
        if len(urlsplit(env["MCP_RESOURCE_URL"]).path) < 2:
            raise ConfigError("MCP_RESOURCE_URL must include the path, for example /mcp")
        clients = (name.strip() for name in env.get("MCP_ALLOWED_CLIENTS", "").split(","))
        return cls(
            resource_url=env["MCP_RESOURCE_URL"],
            issuer=issuer,
            jwks_url=jwks_url,
            scope=env["MCP_SCOPE"],
            allowed_clients=frozenset(filter(None, clients)),
        )


class JwtVerifier:
    def __init__(self, settings: RemoteSettings, keys: jwt.PyJWKClient | None = None):
        self._settings = settings
        self._keys = keys or jwt.PyJWKClient(settings.jwks_url, timeout=5)

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = await anyio.to_thread.run_sync(self._decode, token)
        except jwt.PyJWKClientConnectionError as error:
            log.error("Could not read the signing keys: %s", error)
            return None
        except jwt.PyJWTError as error:
            log.info("Token rejected: %s", error)
            return None
        return AccessToken(
            token=token,
            client_id=claims.get("client_id") or claims.get("azp") or claims["sub"],
            scopes=claims.get("scope", "").split(),
            expires_at=claims["exp"],
            resource=self._settings.resource_url,
            subject=claims["sub"],
            claims={"iss": claims["iss"]},
        )

    def _decode(self, token: str) -> dict:
        claims = jwt.decode(
            token,
            self._keys.get_signing_key_from_jwt(token).key,
            algorithms=["RS256"],
            issuer=self._settings.issuer,
            options={"require": ["exp", "iss", "sub"], "verify_aud": False},
        )
        # Cognito marks its tokens. An ID token proves who someone is, not what they may call.
        if claims.get("token_use", "access") != "access":
            raise jwt.InvalidTokenError("not an access token")
        if not self._meant_for_this_server(claims):
            raise jwt.InvalidAudienceError("issued for another service")
        return claims

    def _meant_for_this_server(self, claims: dict) -> bool:
        audience = claims.get("aud")
        if audience:
            allowed = [audience] if isinstance(audience, str) else audience
            return self._settings.resource_url in allowed
        # Cognito leaves out the audience unless the client asks for one, so name the clients.
        return claims.get("client_id") in self._settings.allowed_clients


def build_app(
    connect: Callable[[], SalesforceClient],
    settings: RemoteSettings,
    rules: Rules | None = None,
    verifier: JwtVerifier | None = None,
    workflow: Workflow | None = None,
    model: Model | None = None,
    renewal_rules: renewals.Rules | None = None,
    offers: frozenset[str] = WITH_MODEL,
) -> Starlette:
    server = build_server(
        connect,
        rules,
        workflow,
        model,
        renewal_rules,
        offers,
        token_verifier=verifier or JwtVerifier(settings),
        auth=AuthSettings(
            issuer_url=settings.issuer,
            resource_server_url=settings.resource_url,
            required_scopes=[settings.scope],
            validate_token_resource=True,
        ),
    )
    url = urlsplit(settings.resource_url)
    return server.streamable_http_app(
        streamable_http_path=url.path,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=[url.netloc]),
    )
