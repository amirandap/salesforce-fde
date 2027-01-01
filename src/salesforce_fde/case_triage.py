"""A new support case: its topic, its priority, its team and the draft of a reply.

The model proposes. This code checks it against the case and its sources, and a person approves it.
What is approved changes the case and leaves the draft as a private comment. Nothing goes to the
customer from here.
"""

import hashlib
import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from . import crm
from .call_notes import amounts, plain
from .changes import Change, Proposal
from .client import SalesforceClient, SalesforceError
from .llm import Model, ModelError
from .prompts import load

MOST_TEXT = 8_000  # characters of the description
MOST_SOURCES = 5
# Checked before any model reads it. It is better to send one too many to a person.
_SENSITIVE = {
    "security": r"hacked|data breach|breached|leaked|phishing|stolen|unauthori[sz]ed|hackea\w+",
    "legal": r"lawyer|attorney|lawsuit|sue you|legal action|gdpr|abogad\w+|demandar\w*",
}
_COMMON = {"with", "from", "have", "this", "that", "when", "para", "como", "cuando", "help", "need"}


class NeedsPerson(Exception):
    """Says why, in words for the channel."""


@dataclass(frozen=True)
class Topic:
    name: str
    queue: str

    @classmethod
    def read(cls, line: str) -> "Topic":
        """From a line of the settings page: Billing > Finance queue."""
        name, _, queue = line.partition(">")
        return cls(name.strip(), queue.strip())


class Sorted(BaseModel):
    topic: str = Field(max_length=80)
    priority: Literal["High", "Medium", "Low"]
    quote: str = Field(min_length=3, max_length=400)
    attention: Literal["none", "security", "legal", "upset"]
    reply: str = Field(max_length=2000)
    sources: list[str] = Field(max_length=MOST_SOURCES)


TOOL = {
    "name": "sort_case",
    "description": "Record the topic, the priority and the draft.",
    "inputSchema": {"json": Sorted.model_json_schema()},
}


def propose(
    client: SalesforceClient, model: Model, case_id: str, topics: list[Topic], articles: str | None
) -> Proposal | None:
    """`articles` is the language of the ones to use.

    Returns None when somebody already closed it. Raises NeedsPerson when a person has to take it.
    """
    case = crm.get_case(client, case_id)
    if case["IsClosed"]:
        return None
    text = f"{case['Subject'] or ''}\n\n{case['Description'] or ''}".strip()
    if kind := sensitive(text):
        raise NeedsPerson(f"It can be about something {kind}")
    if len(text) > MOST_TEXT:
        raise NeedsPerson("It is too long to read")
    found = _sources(client, case, articles)
    prompt = load("case_triage")
    try:
        calls = model.ask("case_triage", prompt, _request(text, topics, found), [TOOL])
        [call] = calls
        answer = Sorted.model_validate(call.input)
    except (ModelError, ValidationError, ValueError):
        raise NeedsPerson("It could not be read") from None
    topic = next((one for one in topics if one.name == answer.topic), None)
    if answer.attention != "none":
        raise NeedsPerson(f"It can be about something {_NAMES[answer.attention]}")
    if not topic or plain(answer.quote) not in plain(text):
        raise NeedsPerson("There is no clear topic for it")
    queue = crm.find_queue(client, topic.queue)
    if not queue:
        raise NeedsPerson(f"There is no queue called {topic.queue} in Salesforce")
    changes: list[Change] = []
    if case["Priority"] != answer.priority:
        changes.append({"field": "Priority", "before": case["Priority"], "after": answer.priority})
    if case["OwnerId"] != queue["Id"]:
        changes.append({"field": "Owner", "before": case["Owner"], "after": queue["Name"]})
    return {
        "id": proposal_id(case["Id"]),
        "opportunity_id": case["Id"],
        "opportunity": f"case {case['CaseNumber']}, {case['Subject'] or 'no subject'}",
        "account": case["Account"],
        "changes": changes,
        "reason": f"{topic.name}: “{answer.quote.strip()}”",
        "requested_by": "Case Triage",
        "source": prompt.id,
        "case": {
            "queue_id": queue["Id"],
            "owner_id": case["OwnerId"],
            "comment": _comment(case["Id"], topic, _draft(answer, found, text), found, answer),
        },
    }


def save(client: SalesforceClient, proposal: Proposal) -> tuple[str, str]:
    """Write what was approved. Safe to repeat: each half is written only if it is not there."""
    wanted, case_id = proposal["case"], proposal["opportunity_id"]
    try:
        case = crm.get_case(client, case_id)
        if case["IsClosed"]:
            return "failed", "The case was closed after this was proposed"
        values, moved = {}, []
        for change in proposal["changes"]:
            field, before, after = change["field"], change["before"], change["after"]
            if field == "Owner":
                field, before, after = "OwnerId", wanted["owner_id"], wanted["queue_id"]
            if case[field] == after:
                continue
            if case[field] != before:
                moved.append(change["field"])
            values[field] = after
        if moved:
            return "failed", f"{', '.join(moved)} changed in Salesforce after this was proposed"
        if values:
            client.update("Case", case_id, values)
        mark = _mark(proposal["id"])
        if not any(mark in body for body in crm.list_comments(client, [case_id], public=False)):
            # Private: the customer does not see it in any portal.
            values = {"ParentId": case_id, "CommentBody": wanted["comment"], "IsPublished": False}
            client.create("CaseComment", values)
    except SalesforceError as error:
        if error.status in (400, 403, 404):
            return "failed", f"Salesforce refused: {error}"
        raise
    except ValueError as problem:
        return "failed", str(problem)
    return "applied", ""


def sensitive(text: str) -> str | None:
    """What a person has to take before any model reads it, in words for the channel."""
    for kind, words in _SENSITIVE.items():
        if re.search(rf"\b(?:{words})\b", text, re.I):
            return _NAMES[kind]
    return None


_NAMES = {"security": "of security", "legal": "legal", "upset": "that made the customer angry"}


def _sources(client: SalesforceClient, case: dict, articles: str | None) -> dict[str, str]:
    """What was answered in closed cases with the same words, and the articles about them."""
    words = [
        word
        for word in dict.fromkeys(re.findall(r"[^\W\d_]{4,}", (case["Subject"] or "").lower()))
        if word not in _COMMON
    ][:5]
    if not words:
        return {}
    found = {}
    if articles:
        for one in crm.search_articles(client, words, articles, MOST_SOURCES):
            found[one["Id"]] = f"Article: {one['Title']}\n{one['Summary'] or ''}"
    for one in crm.search_solved_cases(client, words, MOST_SOURCES):
        if said := crm.list_comments(client, [one["Id"]], public=True):
            found[one["Id"]] = f"Case {one['CaseNumber']}: {one['Subject']}\n{said[-1]}"
    return dict(list(found.items())[:MOST_SOURCES])


def _draft(answer: Sorted, found: dict[str, str], text: str) -> str:
    """The reply, or nothing when its sources do not hold it up."""
    used = [found[one] for one in answer.sources if one in found]
    if not answer.reply.strip() or not used or len(used) != len(answer.sources):
        return ""
    if amounts(answer.reply) - amounts("\n".join([text, *used])):
        return ""
    return answer.reply.strip()


def _comment(case_id: str, topic: Topic, draft: str, found: dict[str, str], answer: Sorted) -> str:
    lines = [f"{_mark(proposal_id(case_id))}. Topic: {topic.name}."]
    if draft:
        names = [found[one].split("\n")[0] for one in answer.sources]
        lines += ["", "Draft of a reply, not sent:", draft, "", f"Based on: {'; '.join(names)}"]
    else:
        lines.append("No draft: nothing that was answered before covers it.")
    return "\n".join(lines)[:4000]


def proposal_id(case_id: str) -> str:
    """One for each case, so a repeated message proposes nothing new."""
    return hashlib.sha256(f"case {case_id}".encode()).hexdigest()[:32]


def _mark(proposal: str) -> str:
    return f"Triage {proposal[:12]}"


def _request(text: str, topics: list[Topic], found: dict[str, str]) -> str:
    sources = "\n".join(f'<source id="{key}">\n{body}\n</source>' for key, body in found.items())
    return (
        f"Topics: {', '.join(topic.name for topic in topics)}\n\n"
        f"Sources:\n{sources or 'None'}\n\n<case>\n{text}\n</case>"
    )
