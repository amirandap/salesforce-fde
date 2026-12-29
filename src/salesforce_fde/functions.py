"""Entry points for AWS Lambda. The image runs them with `python -m awslambdaric`."""

import os
from functools import lru_cache
from typing import Any

from mangum import Mangum

from .cli import connect
from .http import JwtVerifier, RemoteSettings, build_app
from .pipeline import Rules


@lru_cache(maxsize=1)
def _remote() -> tuple[RemoteSettings, JwtVerifier]:
    settings = RemoteSettings.from_env(os.environ)
    return settings, JwtVerifier(settings)


def mcp(event: dict, context: Any) -> dict:
    """One API Gateway request. The Salesforce session and the signing keys outlive it."""
    settings, verifier = _remote()
    app = build_app(connect, settings, Rules.from_env(os.environ), verifier)
    # The app object serves a single start and stop, and Mangum does both on every request.
    return Mangum(app, lifespan="on")(event, context)
