"""A small sample org that answers the SOQL this project writes, backed by SQLite.

It lets the cases check which records come back, not just what the query looks like.
It fails loudly on anything outside that SOQL subset.
"""

import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

RECORDS = Path(__file__).parent / "sample_records.json"
_QUERY = re.compile(r"SELECT (?P<fields>.+?) FROM (?P<table>\w+)(?P<rest>.*)", re.S)
_STRING = re.compile(r"(?P<like>LIKE )?'(?P<body>(?:\\.|[^'\\])*)'", re.S)
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?\b")

CREATED = "2026-12-28T15:00:00.000+0000"  # the moment in which the cases happen


class SampleOrg:
    def __init__(self, records: Path = RECORDS):
        self.queries: list[str] = []
        self.created = CREATED
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        for table, rows in json.loads(records.read_text()).items():
            columns = ", ".join(f'"{name}"' for name in rows[0])
            marks = ", ".join("?" for _ in rows[0])
            self._db.execute(f'CREATE TABLE "{table}" ({columns})')
            self._db.executemany(
                f'INSERT INTO "{table}" VALUES ({marks})', [tuple(row.values()) for row in rows]
            )

    def query(self, soql: str) -> Iterator[dict]:
        self.queries.append(soql)
        match = _QUERY.fullmatch(soql)
        if not match:
            raise ValueError(f"Not a SELECT: {soql}")
        fields = [name.strip() for name in match["fields"].split(",")]
        columns = ", ".join(f'"{name}"' for name in fields)
        sql = f'SELECT {columns} FROM "{match["table"]}"{_to_sql(match["rest"])}'
        for row in self._db.execute(sql):
            yield _nest(dict(zip(fields, row, strict=True)))

    def create(self, table: str, values: dict) -> None:
        """Adds a record with the values that Salesforce puts by itself."""
        first = self._db.execute(f'SELECT * FROM "{table}"').fetchone()
        count = self._db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        row = dict.fromkeys(first.keys()) | values
        row |= {"Id": f"{first['Id'][:3]}{count + 900:012}AAA", "CreatedDate": self.created}
        if table == "Case":
            row |= {"CaseNumber": f"{count + 1000:08}", "IsClosed": False}
        columns = ", ".join(f'"{name}"' for name in row)
        marks = ", ".join("?" for _ in row)
        self._db.execute(f'INSERT INTO "{table}" ({columns}) VALUES ({marks})', [*row.values()])


def _to_sql(rest: str) -> str:
    """Translate outside string literals only, so text typed by a caller is never rewritten."""
    parts, position = [], 0
    for match in _STRING.finditer(rest):
        parts += [_plain(rest[position : match.start()]), _literal(match)]
        position = match.end()
    return "".join([*parts, _plain(rest[position:])])


def _plain(sql: str) -> str:
    sql = sql.replace("!= null", "IS NOT NULL").replace("= null", "IS NULL")
    sql = re.sub(r"\b([A-Z]\w*\.[A-Z]\w*)\b", r'"\1"', sql)
    # Records carry times the way the API returns them, 2026-12-29T14:00:00.000+0000.
    return _DATE.sub(lambda m: f"'{m[0].replace('Z', '.000+0000')}'", sql)


def _literal(match: re.Match) -> str:
    keep_wildcards = r"\\([^%_])" if match["like"] else r"\\(.)"
    value = re.sub(keep_wildcards, r"\1", match["body"]).replace("'", "''")
    return f"LIKE '{value}' ESCAPE '\\'" if match["like"] else f"'{value}'"


def _nest(row: dict) -> dict:
    record: dict = {}
    for name, value in row.items():
        parent, _, child = name.partition(".")
        if child:
            # Without a related record Salesforce sends null, not an object full of nulls.
            known = record.setdefault(parent, None)
            if value is not None or known:
                record[parent] = {**(known or {}), child: value}
        else:
            record[name] = bool(value) if name.startswith("Is") else value
    return record
