"""A question from Slack, answered with the same tools that assistants use.

The model picks tools and never writes a query. Its answer is checked before anyone reads it:
each record has to be one that a tool returned, and each figure too.
"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from mcp import Client
from mcp.server import MCPServer
from pydantic import BaseModel, Field, ValidationError

from . import crm
from .call_notes import amounts
from .llm import Model, ModelError, ToolCall
from .prompts import load

MOST_CALLS = 4
MOST_RESULT = 12_000  # characters of one result that the model gets
MOST_QUESTION = 2_000


class Reply(BaseModel):
    text: str = Field(min_length=1, max_length=1500)
    records: list[str] = Field(max_length=20)
    found: bool


REPLY = {
    "name": "reply",
    "description": "Answer the question, or say why it cannot be answered. It ends the work.",
    "inputSchema": {"json": Reply.model_json_schema()},
}


class NoAnswer(Exception):
    """There is an answer, but it did not pass the checks."""


@dataclass
class Answer:
    text: str
    links: dict[str, str] = field(default_factory=dict)  # Id to name
    tools: list[str] = field(default_factory=list)
    found: bool = True


def answer(
    question: str,
    server: MCPServer,
    model: Model,
    once: Callable[[Callable[[], Any]], bool] = lambda run: run() or True,
) -> Answer:
    """`once` runs a call that proposes something, and says False if it already ran."""
    return asyncio.run(_answer(question[:MOST_QUESTION], server, model, once))


async def _answer(question: str, server: MCPServer, model: Model, once) -> Answer:
    async with Client(server) as client:
        try:
            return await _work(client, question, server, model, once)
        except (LookupError, ModelError, NoAnswer) as error:
            problem = error  # leaving with it would wrap it in a group of errors
    raise problem


async def _work(client: Client, question: str, server: MCPServer, model: Model, once) -> Answer:
    prompt, seen, used = load("crm_question"), [], []
    names: dict[str, str] = {}
    offered = {tool.name: tool for tool in (await client.list_tools()).tools}
    tools = [
        {"name": t.name, "description": t.description, "inputSchema": {"json": t.input_schema}}
        for t in offered.values()
    ]
    for turn in range(MOST_CALLS + 1):
        # The last turn is only to answer.
        left = [*tools, REPLY] if turn < MOST_CALLS else [REPLY]
        calls = model.ask("crm_question", prompt, _request(question, server, seen), left)
        if len(calls) != 1:
            raise ModelError("The model did not choose one tool")
        [call] = calls
        if call.name == "reply":
            return _check(call, question, seen, names, used)
        if call.name not in offered or turn == MOST_CALLS:
            raise ModelError(f"There is no tool called {call.name}")
        used.append(call.name)
        if not offered[call.name].annotations.read_only_hint:
            return await _propose(client, call, once, used)
        result = await client.call_tool(call.name, call.input)
        content = result.content[0].text if result.is_error else result.structured_content
        _remember(content, names)
        seen.append(_shown(call, content))
    raise ModelError("The model did not answer")


async def _propose(client: Client, call: ToolCall, once, used: list[str]) -> Answer:
    """Asking for a change ends the question. What happens next is decided in the channel."""
    if not once(lambda: None):
        return Answer("I may have sent this for approval already. Look in the channel.", tools=used)
    result = await client.call_tool(call.name, call.input)
    if result.is_error:
        return Answer(f"I could not propose it. {result.content[0].text}", tools=used, found=False)
    sent = result.structured_content
    return Answer(
        f"Sent for approval, nothing has changed yet: {sent['opportunity']}.",
        tools=used,
    )


def _request(question: str, server: MCPServer, seen: list[str]) -> str:
    return "\n\n".join(
        [
            f"Today is {crm.date.today():%A, %Y-%m-%d}.",
            f"About the tools: {server.instructions}",
            *seen,
            f"Question: {question}",
        ]
    )


def _shown(call: ToolCall, content: Any) -> str:
    text = json.dumps(content, ensure_ascii=False, default=str)
    count = sum(len(rows) for rows in _lists(content))
    cut = f"\n(cut, it has {len(text)} characters)" if len(text) > MOST_RESULT else ""
    asked = json.dumps(call.input, default=str)
    return (
        f'<result tool="{call.name}" input={asked}>\nRecords: {count}\n{text[:MOST_RESULT]}{cut}\n'
        "</result>"
    )


def _lists(content: Any) -> list[list]:
    values = content.values() if isinstance(content, dict) else []
    return [value for value in values if isinstance(value, list)]


def _remember(content: Any, names: dict[str, str]) -> None:
    """Every record of a result, with the name that its link gets."""
    if isinstance(content, list):
        for one in content:
            _remember(one, names)
    elif isinstance(content, dict):
        if "Id" in content:
            known = (content.get(key) for key in ("Name", "Subject", "ContractNumber"))
            names[content["Id"]] = next(filter(None, known), content["Id"])
        for value in content.values():
            _remember(value, names)


def _check(
    call: ToolCall, question: str, seen: list[str], names: dict[str, str], used: list[str]
) -> Answer:
    try:
        reply = Reply.model_validate(call.input)
    except ValidationError:
        raise ModelError("The model did not answer in the expected form") from None
    if unknown := [one for one in reply.records if one not in names]:
        raise NoAnswer(f"{len(unknown)} records that no tool returned")
    # What comes after "input" is what the model asked for, so it proves nothing.
    results = "\n".join(one.split("\n", 1)[1] for one in seen)
    if unknown := amounts(reply.text) - amounts(f"{results}\n{question}"):
        raise NoAnswer(f"{len(unknown)} figures that no tool returned")
    if reply.found and not reply.records:
        raise NoAnswer("an answer without its records")
    links = {one: names[one] for one in reply.records}
    return Answer(reply.text, links, used, reply.found)
