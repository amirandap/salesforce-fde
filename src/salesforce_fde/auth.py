from dataclasses import dataclass, field

import httpx

from .config import Settings


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class Token:
    access_token: str = field(repr=False)
    instance_url: str


def fetch_token(settings: Settings, http: httpx.Client) -> Token:
    """OAuth 2.0 client credentials flow against the org's My Domain."""
    response = http.post(
        f"{settings.domain}/services/oauth2/token",
        data={
            "grant_type": "client_credentials",
            "client_id": settings.client_id,
            "client_secret": settings.client_secret,
        },
    )
    if response.status_code != 200:
        status = response.status_code
        raise AuthError(f"Salesforce rejected the login ({status}): {_reason(response)}")
    body = response.json()
    return Token(access_token=body["access_token"], instance_url=body["instance_url"])


def _reason(response: httpx.Response) -> str:
    try:
        body = response.json()
        return body.get("error_description") or body.get("error") or "unknown error"
    except ValueError:
        return "non-JSON response"
