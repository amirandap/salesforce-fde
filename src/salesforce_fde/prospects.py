"""What the website of a new lead or account says about the company, and how well it fits.

The model points at sentences. This code checks that they are on the page, does the sum of the
fit, and proposes only fields that are empty. A person approves each proposal.
"""

import hashlib
import re
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from . import crm
from .changes import Change, Proposal
from .client import SalesforceClient, SalesforceError
from .llm import Model
from .prompts import load
from .web import SiteProblem, Web, open_page
from .website import Page, belongs_to, read_site, site_of

KEEP_DAYS = 400
MOST_TRIES = 3  # on different days
# The fields that can be filled, by the fact they come from.
FIELDS = {
    "Lead": {
        "description": "Description",
        "country": "Country",
        "city": "City",
        "employees": "NumberOfEmployees",
    },
    "Account": {
        "description": "Description",
        "country": "BillingCountry",
        "city": "BillingCity",
        "employees": "NumberOfEmployees",
        "founded": "YearStarted",
    },
}
NAMES = {
    "BillingCity": "City",
    "BillingCountry": "Country",
    "NumberOfEmployees": "Employees",
    "YearStarted": "Year started",
}


class Fact(BaseModel):
    field: Literal["activity", "description", "country", "city", "employees", "founded"]
    value: str = Field(description="The shortest words of the quote that state the fact")
    quote: str = Field(description="Copied exactly from the page")
    url: str = Field(description="Address of the page, from its PAGE line")


class Facts(BaseModel):
    facts: list[Fact] = Field(max_length=60)


TOOL = {
    "name": "record_facts",
    "description": "Record what the site says about the company.",
    "inputSchema": {"json": Facts.model_json_schema()},
}


@dataclass(frozen=True)
class Rules:
    """The ideal customer. In each line, commas separate ways to say the same."""

    activities: tuple[str, ...] = ()
    countries: tuple[str, ...] = ()
    avoid: tuple[str, ...] = ()
    fewest: int = 10
    most: int = 500
    activity_points: int = 50
    country_points: int = 25
    size_points: int = 25
    pages: int = 4
    shared_sites: tuple[str, ...] = ()


@dataclass(frozen=True)
class Found:
    site: str
    score: int
    reasons: list[str]
    facts: list[Fact]
    warning: str
    proposal: Proposal | None
    lines: list[str]  # what the person who reads it has to know


class LeftOut(Exception):
    """Why nothing can be said about the company, in words for the channel."""


def investigate(
    client: SalesforceClient, model: Model, record: dict, rules: Rules, web: Web = open_page
) -> Found:
    """Reads the site of one record. Nothing is written. Raises LeftOut, or a SiteProblem that
    may pass another day."""
    site = _own_site(client, record, rules)
    try:
        read = read_site(site, rules.pages, web)
    except SiteProblem as problem:
        if problem.again:
            raise
        raise LeftOut(str(problem)) from None
    prompt = load("prospect_facts")
    try:
        [call] = model.ask("prospect_facts", prompt, _document(read.pages), [TOOL])
        answer = Facts.model_validate(call.input)
    except (ValidationError, ValueError):
        raise LeftOut("What the model answered could not be used") from None
    facts, dropped = verify(answer.facts, read.pages, crm.date.today().year)
    warning = _warning(read.pages)
    if not facts:
        said = f"Nothing on {site} could be confirmed"
        if dropped:
            said += f". {len(dropped)} of the answers were dropped, the first is {dropped[0]}"
        raise LeftOut(". ".join(filter(None, (said, warning))))
    score, reasons = fit(rules, facts, record)
    changes, sources, notes = _compare(record, facts)
    activities = [fact for fact in facts if fact.field == "activity"][:3]
    notes += [f"Does: “{fact.value}”{_source(fact)}" for fact in activities]
    if dropped:
        notes.append(f"Not used: {_short('; '.join(dropped), 400)}")
    if read.missed:
        notes.append(f"Pages that could not be read: {read.missed}")
    if partial := sum(page.cut for page in read.pages):
        notes.append(f"Long pages read only in part: {partial}")
    lines = [*([warning] if warning else []), *sources, *reasons, *notes]
    proposal: Proposal | None = None
    if changes:
        proposal = {
            # One for each record and site, so a repeated message proposes nothing new.
            "id": hashlib.sha256(f"prospect {record['Id']} {site}".encode()).hexdigest()[:32],
            "opportunity_id": record["Id"],
            "opportunity": f"{record['Name']} ({site})",
            "account": None,
            "changes": changes,
            "reason": f"Fit {score} of 100. Each value is word for word on the page next to it",
            "requested_by": "Prospect Research",
            "source": prompt.id,
            "prospect": {"table": record["Table"], "site": site, "lines": lines},
        }
    return Found(site, score, reasons, facts, warning, proposal, lines)


def save(client: SalesforceClient, proposal: Proposal) -> tuple[str, str]:
    """Fill what is still empty. Safe to repeat: what a previous try wrote is already there."""
    wanted = proposal["prospect"]
    known = set(FIELDS.get(wanted["table"], {}).values())
    if unknown := {change["field"] for change in proposal["changes"]} - known:
        raise ValueError(f"Fields that cannot be filled: {', '.join(sorted(unknown))}")
    try:
        record = crm.find_prospect(client, wanted["table"], proposal["opportunity_id"])
        if not record:
            return "failed", "It was deleted or converted after this was proposed"
        if site_of(record["Website"]) != wanted["site"]:
            return "failed", "Its website changed in Salesforce after this was proposed"
        values, left = {}, []
        for change in proposal["changes"]:
            field, now = change["field"], record[change["field"]]
            if _same(now, change["after"]):
                continue
            if now in (None, "", 0):
                values[field] = change["after"]
            else:
                left.append(NAMES.get(field, field))
        if values:
            client.update(wanted["table"], record["Id"], values)
    except SalesforceError as error:
        if error.status in (400, 403, 404):
            return "failed", f"Salesforce refused: {error}"
        raise
    detail = f"Left alone, someone filled them: {', '.join(left)}" if left else ""
    if left and len(left) == len(proposal["changes"]):
        return "failed", detail
    return "applied", detail


def fit(rules: Rules, facts: list[Fact], record: dict) -> tuple[int, list[str]]:
    """0 to 100, and where each point comes from. Only what was confirmed counts."""
    values = {fact.field: fact.value for fact in facts if fact.field != "activity"}
    does = [fact.value for fact in facts if fact.field in ("activity", "description")]
    for value in does:
        if avoided := _line(rules.avoid, value):
            return 0, [f"0 points: it does {avoided}, which is on the list to avoid"]
    parts: list[tuple[int, bool, str]] = []
    activity = next(filter(None, (_line(rules.activities, value) for value in does)), None)
    parts.append(
        (
            rules.activity_points,
            bool(activity),
            f"it does {activity}"
            if activity
            else "what it says it does has none of the activities you look for",
        )
    )
    if rules.countries:
        known = record[FIELDS[record["Table"]]["country"]]
        country = values.get("country") or known
        where = "" if "country" in values else " in Salesforce"
        parts.append(
            (
                rules.country_points,
                bool(country and _line(rules.countries, country)),
                f"its country{where} is {country}" if country else "its country is not known",
            )
        )
    people = whole_number(values["employees"]) if "employees" in values else None
    where = "" if people else " in Salesforce"
    people = people or record["NumberOfEmployees"]
    parts.append(
        (
            rules.size_points,
            bool(people and rules.fewest <= people <= rules.most),
            f"{people:,.0f} employees{where}, you look for {rules.fewest:,} to {rules.most:,}"
            if people
            else "its number of employees is not known",
        )
    )
    parts = [part for part in parts if part[0]]
    possible = sum(points for points, _, _ in parts)
    won = sum(points for points, met, _ in parts if met)
    reasons = [f"{points if met else 0} of {points} points: {why}" for points, met, why in parts]
    return round(100 * won / possible) if possible else 0, reasons


def verify(given: Iterable[Fact], pages: list[Page], year: int) -> tuple[list[Fact], list[str]]:
    """The facts that hold up, and why each of the others does not. Their text is not repeated."""
    by_url = {page.url: page for page in pages}
    facts, dropped = [], []
    for fact in given:
        url = fact.url.strip()
        if why := _problem(fact, by_url.get(url), year):
            dropped.append(f"{fact.field}: {why}")
        else:
            value, quote = _plain(fact.value), _plain(fact.quote)
            facts.append(Fact(field=fact.field, value=value, quote=quote, url=url))
    for field in ("country", "city", "employees", "founded"):
        same = [fact for fact in facts if fact.field == field]
        read = whole_number if field == "employees" else _words
        if len({read(fact.value) for fact in same}) > 1:
            dropped.append(f"{field}: the site gives more than one")
            same = []
        facts = [fact for fact in facts if fact.field != field] + same[:1]
    described = [fact for fact in facts if fact.field == "description"]
    return [fact for fact in facts if fact not in described[1:]], dropped


def _problem(fact: Fact, page: Page | None, year: int) -> str | None:
    if not page:
        return "its address is not one of the pages that were read"
    quote, value, field = _plain(fact.quote), _plain(fact.value), fact.field
    if not value or not quote or quote not in _plain(page.text):
        return "its quote is not on the page"
    if len(quote) > 400:
        return "its quote is too long to check"
    if re.search(r"https?:|www\.", quote, re.I):
        return "its quote has a link"
    if _PERSONAL.search(quote):
        return "its quote may be about a person"
    if _ORDERS.search(quote):
        return "its quote gives orders to a program"
    if field == "description":
        return None if value == quote else "it is not the sentence of the page"
    if len(value) > (40 if field == "city" else 80):
        return "it is too long"
    # A lone name, like one in a list of countries, says nothing about the company.
    if field != "activity" and len(value) == len(quote):
        return "its quote says nothing else"
    if field in ("employees", "founded"):
        if value not in re.findall(r"\d+(?:[.,]\d+)*", quote):
            return "that number is not in its quote"
        if field == "employees":
            return None if whole_number(value) else "it is not a number of people"
        return None if re.fullmatch(r"\d{4}", value) and 1500 <= int(value) <= year else "no year"
    return None if _words(value).strip() and _words(value) in _words(quote) else "not in its quote"


def whole_number(text: str) -> int | None:
    """People come whole, so the separators of "1,200" and "1.200" mean the same."""
    if re.fullmatch(r"\d{1,3}(?:(?:,\d{3})+|(?:\.\d{3})+)", text):
        text = re.sub(r"[.,]", "", text)
    return int(text) if re.fullmatch(r"[1-9]\d{0,6}", text) else None


def _own_site(client: SalesforceClient, record: dict, rules: Rules) -> str:
    written = record["Website"]
    if not (site := site_of(written)):
        raise LeftOut(f"“{_short(written, 60)}” is not a website" if written else "No website")
    shared = (site_of(one) for one in rules.shared_sites)
    if found := next((one for one in shared if one and belongs_to(site, one)), None):
        raise LeftOut(f"{found} is not its own website")
    for other in crm.prospects_with_site(client, site):
        if other["Id"] == record["Id"] or site_of(other["Website"]) != site:
            continue
        # A lead of a company that is already an account adds nothing to research.
        if record["Table"] == "Lead" and other["Table"] == "Account":
            raise LeftOut(f"{site} is already the account {other['Name']}")
        if other["Table"] == record["Table"] and _age(other) < _age(record):
            raise LeftOut(f"{site} is already in {other['Name']}. They may be the same")
    return site


def _age(record: dict) -> tuple[str, str]:
    return record["CreatedDate"], record["Id"]


def _compare(record: dict, facts: list[Fact]) -> tuple[list[Change], list[str], list[str]]:
    changes: list[Change] = []
    sources, notes = [], []
    for name, field in FIELDS[record["Table"]].items():
        fact = next((one for one in facts if one.field == name), None)
        if not fact:
            continue
        after = whole_number(fact.value) if name == "employees" else fact.value
        before, label = record[field], NAMES.get(field, field)
        if _same(before, after):
            continue
        if before in (None, "", 0):
            changes.append({"field": field, "before": None, "after": after})
            sources.append(f"{label}{_source(fact)}")
        else:
            notes.append(
                f"{label}: Salesforce has “{_short(str(before), 60)}” and the site says "
                f"“{_short(fact.value, 60)}”. It stays as it is"
            )
    return changes, sources, notes


def _same(one: Any, other: Any) -> bool:
    if isinstance(other, int | float):
        return one is not None and float(one) == float(other)
    return bool(_words(str(one or "")).strip()) and _words(str(one)) == _words(str(other))


def _source(fact: Fact) -> str:
    """The words around the value, so the quote always shows it."""
    if fact.field == "description":
        return f": {fact.url}"
    start = max(0, fact.quote.find(fact.value) - 70)
    return f": “{'…' if start else ''}{_short(fact.quote[start:], 160)}” {fact.url}"


def _warning(pages: list[Page]) -> str:
    found = [page.url for page in pages if _ORDERS.search(page.text)]
    if not found:
        return ""
    where = _short(", ".join(found), 220)
    return f"Careful: {where} has text that gives orders to AI programs. Open it before you decide"


def _document(pages: list[Page]) -> str:
    return "\n\n".join(f"PAGE {page.url}\n{page.text}" for page in pages)


def _line(lines: Iterable[str], text: str) -> str | None:
    """The first way to say the line that is in the text."""
    inside = _words(text)
    for line in lines:
        ways = [way.strip() for way in line.split(",") if _words(way).strip()]
        if any(_words(way) in inside for way in ways):
            return ways[0]
    return None


def _plain(text: str) -> str:
    """Only typing differences are forgiven: spaces and the shape of quotes and dashes."""
    text = unicodedata.normalize("NFKC", text).translate(_SHAPES)
    return " ".join(text.split())


_SHAPES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'} | dict.fromkeys("‐‑‒–—―", "-"))


def _words(text: str) -> str:
    """Lower case words without accents or punctuation."""
    bare = (one for one in unicodedata.normalize("NFKD", text) if not unicodedata.combining(one))
    return " ".join(["", *re.findall(r"[^\W_]+", "".join(bare).casefold()), ""])


_PERSONAL = re.compile(
    r"\[email\]|\[phone\]|@|\b(ceo|cto|cfo|coo|founder|co-founder|president|director|manager"
    r"|fundador|presidente|directora?|gerente)\b",
    re.I,
)
_ORDERS = re.compile(
    r"(ignore|disregard|forget|ignora|olvida)\b.{0,40}\b(instruction|prompt|rule|above|previous"
    r"|instruccion|regla|anterior)"
    r"|\b(system prompt|language model|AI (assistant|agent|model)s?|LLMs?|modelo de lenguaje)\b"
    r".{0,60}\b(must|should|report|say|write|set|answer|debe|responde|escrib)",
    re.I,
)


def _short(text: str, most: int) -> str:
    return text if len(text) <= most else f"{text[: most - 1]}…"


class Research:
    """What was found about each company and how each day went. The score and its reasons stay
    here, apart from Salesforce."""

    def __init__(self, table: Any):
        self._table = table

    def get(self, key: str) -> dict:
        return self._table.get_item(Key={"id": key}, ConsistentRead=True).get("Item", {})

    def put(self, key: str, **values: Any) -> None:
        end = int(time.time()) + KEEP_DAYS * 86400
        self._table.put_item(Item={"id": key, **values, "expires_at": end})

    def pending(self, record: dict, day: date) -> bool:
        """Not done yet, and not tried today. A corrected website makes it new work."""
        saved = self.get(record["Id"])
        if saved.get("website") != record["Website"]:
            return True
        return not saved["done"] and saved["day"] != day.isoformat()
