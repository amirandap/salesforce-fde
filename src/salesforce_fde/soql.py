"""Safe values for SOQL. Everything that comes from a caller goes through here."""

import re

_ID = re.compile(r"[a-zA-Z0-9]{15}(?:[a-zA-Z0-9]{3})?")


def text(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    escaped = escaped.replace("\n", "\\n").replace("\r", "\\r")
    return f"'{escaped}'"


def contains(value: str) -> str:
    """A LIKE pattern where % and _ typed by the caller are plain characters."""
    literal = text(value)[1:-1].replace("%", "\\%").replace("_", "\\_")
    return f"'%{literal}%'"


def record_id(value: str) -> str:
    if not _ID.fullmatch(value):
        raise ValueError(f"Not a Salesforce record id: {value!r}")
    return f"'{value}'"
