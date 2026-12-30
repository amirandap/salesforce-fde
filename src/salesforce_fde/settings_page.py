"""The page where the team edits its settings, and the API behind it.

API Gateway checks the token and its scope. Only people in the admins group get further.
"""

import json
import os
from importlib.resources import files
from typing import Any

from . import telemetry
from .aws import email_of, operating_settings
from .operating import Conflict, InvalidSettings, Operating

ADMINS = "admins"
_FILES = {"index.html": "text/html", "app.js": "text/javascript", "app.css": "text/css"}


def handler(event: dict, context: Any) -> dict:
    method = event["requestContext"]["http"]["method"]
    path = event["rawPath"]
    if path == "/settings/config.json":
        return _json(200, {"sign_in": os.environ["SIGN_IN_URL"], "client": os.environ["CLIENT_ID"]})
    if path != "/api/settings":
        return _file(path.removeprefix("/settings").strip("/") or "index.html")
    claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
    if ADMINS not in claims.get("cognito:groups", "").strip("[]").replace(",", " ").split():
        return _json(403, {"error": f"Only people in the {ADMINS} group can see this"})
    with telemetry.operation(f"settings.{method.lower()}") as record:
        status, body = _save(event, claims["sub"]) if method == "PUT" else (200, _read())
        record["status"] = status
        return _json(status, body)


def _read() -> dict:
    history = operating_settings().history()
    defaults = Operating().model_dump()
    values = defaults | (history[0]["values"] if history else {})
    return {
        "version": history[0]["version"] if history else 0,
        "values": values,
        "defaults": defaults,
        "history": history,
    }


def _save(event: dict, user: str) -> tuple[int, dict]:
    try:
        request = json.loads(event.get("body") or "")
        values, based_on = dict(request["values"]), int(request["version"])
    except (KeyError, TypeError, ValueError):
        return 400, {"error": "Send version and values"}
    try:
        operating_settings().save(values, based_on, email_of(user))
    except InvalidSettings as error:
        return 422, {"fields": error.fields}
    except Conflict:
        return 409, {"error": "Someone else saved while you were editing. Reload to see it."}
    return 200, _read()


def _file(name: str) -> dict:
    if name not in _FILES:
        return _json(404, {"error": "Not found"})
    policy = f"default-src 'self'; connect-src 'self' {os.environ['SIGN_IN_URL']}; "
    policy += "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    headers = {
        "content-type": f"{_FILES[name]}; charset=utf-8",
        "content-security-policy": policy,
        "x-content-type-options": "nosniff",
        "referrer-policy": "no-referrer",
        "cache-control": "no-cache",
    }
    content = (files(__package__) / "settings_ui" / name).read_text()
    return {"statusCode": 200, "headers": headers, "body": content}


def _json(status: int, body: dict) -> dict:
    headers = {"content-type": "application/json", "cache-control": "no-store"}
    return {"statusCode": status, "headers": headers, "body": json.dumps(body)}
