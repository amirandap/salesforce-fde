"""Run the cases against the sample org and report which ones pass.

    python -m evals.run [--case ID] [--output results.jsonl]
    python -m evals.run --live [--save-answers] [--bucket NAME --commit SHA]

Most cases hold a question, the tool call that answers it and what must come back. The calls go
through the MCP server, the same way a client makes them. The cases in tool_choice hold only the
question, and a model has to pick the tool.

Without --live the model is a file with recorded answers. With it, the cases call Bedrock and
the run is compared with the last release.
"""

import argparse
import asyncio
import json
import os
import time
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

import boto3
import httpx
from jsonschema import ValidationError, validate
from mcp import Client
from mcp.server import MCPServer

from salesforce_fde import (
    call_notes,
    case_triage,
    crm,
    customer_email,
    phone,
    prompts,
    prospects,
    questions,
    telemetry,
)
from salesforce_fde.client import SalesforceError
from salesforce_fde.llm import Bedrock, ModelError
from salesforce_fde.prompts import Prompt
from salesforce_fde.server import build_server
from salesforce_fde.web import Answer, SiteProblem

from . import history
from .models import Live, Recorded
from .sample_org import SampleOrg

CASES = Path(__file__).parent / "cases"
TOLD = ("Negotiation/Review = we are finishing the contract",)
TODAY = date(2026, 12, 28)  # the sample records are written around this day


class _FixedDate(date):
    @classmethod
    def today(cls) -> date:
        return TODAY


def load_cases(folder: Path = CASES) -> list[dict]:
    cases = [
        {"suite": path.stem, **json.loads(line)}
        for path in sorted(folder.glob("*.jsonl"))
        for line in path.read_text().splitlines()
        if line.strip()
    ]
    ids = [case["id"] for case in cases]
    repeated = {case_id for case_id in ids if ids.count(case_id) > 1}
    if repeated:
        raise ValueError(f"Repeated case ids: {', '.join(sorted(repeated))}")
    return cases


async def run_case(client: Client, case: dict) -> dict:
    started = time.perf_counter()
    result = await client.call_tool(case["tool"], case["arguments"])
    error = result.content[0].text if result.is_error else None
    returned = _summary({} if result.is_error else result.structured_content)
    expected = {name: case[f"expected_{name}"] for name in returned if f"expected_{name}" in case}
    if "expected_error" in case:
        passed = error is not None and case["expected_error"] in error
    else:
        passed = error is None and all(_same(returned[name], expected[name]) for name in expected)
    return {
        "suite": case["suite"],
        "case": case["id"],
        "passed": passed,
        "expected": expected or case.get("expected_error"),
        "returned": returned,
        "error": error,
        "duration_ms": _since(started),
    }


async def run_choice(server: MCPServer, client: Client, model: Recorded | Live, case: dict) -> dict:
    """Which tool does a model call first, given what the server says about itself?"""
    started = time.perf_counter()
    prompt = Prompt("server-instructions", server.instructions)
    listed = {tool.name: tool for tool in (await client.list_tools()).tools}
    tools = [
        {"name": t.name, "description": t.description, "inputSchema": {"json": t.input_schema}}
        for t in listed.values()
    ]
    error, returned = None, {"tool": "", "input": {}}
    try:
        text = f"Today is {TODAY:%A, %Y-%m-%d}.\n\n{case['question']}"
        if calls := model.ask("tool_choice", prompt, text, tools):
            returned = {"tool": calls[0].name, "input": calls[0].input}
            if calls[0].name not in listed:
                raise ModelError(f"There is no tool called {calls[0].name}")
            validate(calls[0].input, listed[calls[0].name].input_schema)
    except (LookupError, ModelError) as problem:
        error = str(problem)
    except ValidationError as problem:
        error = problem.message
    expected = {"tool": case["expected_tool"], "input": case.get("expected_input", {})}
    return {
        "suite": case["suite"],
        "case": case["id"],
        "passed": error is None
        and returned["tool"] == expected["tool"]
        and all(returned["input"].get(k) == value for k, value in expected["input"].items()),
        "expected": expected,
        "returned": returned,
        "error": error,
        "duration_ms": _since(started),
    }


def run_email(org: SampleOrg, model: Recorded | Live, case: dict) -> dict:
    """What an email proposes, or why it goes to a person."""
    started = time.perf_counter()
    error, changes = None, {}
    mail = {
        "id": "0" * 32,
        "route": "call_to_crm",
        "verified": True,
        "subject": "Our deal",
        "received_at": f"{TODAY}T15:00:00Z",
        "text": case["question"],
        **case["mail"],
    }
    record: dict = {}
    try:
        found, problems = customer_email.work_out(
            org, model, customer_email.Mail.model_validate(mail), case.get("activities", False)
        )
        for one in found:
            changes |= {change["field"]: change["after"] for change in one["changes"]}
            if "record" in one:
                record = {"table": one["record"]["table"], **one["record"]["values"]}
        if problems:
            error = "; ".join(problems)
    except LookupError as problem:
        error = str(problem)
    if "expected_record" in case:
        expected = case["expected_record"]
        right = all(_same(record.get(name), value) for name, value in expected.items())
    elif "expected_changes" in case:
        expected = case["expected_changes"]
        right = _same(changes, expected)
    else:
        expected, right = {}, not record and not changes
    if "expected_error" in case:
        expected = case["expected_error"]
        right = right and error is not None and expected in error
    else:
        right = right and error is None
    return {
        "suite": case["suite"],
        "case": case["id"],
        "passed": right,
        "expected": expected,
        "returned": {"changes": changes, "record": record},
        "error": error,
        "duration_ms": _since(started),
    }


def run_question(org: SampleOrg, model: Recorded | Live, case: dict) -> dict:
    """A question in Slack: what it uses, and what it answers."""
    started = time.perf_counter()
    error, returned = None, {}
    # Writing with the model has its own cases.
    workflow = NobodyDecided() if case.get("can_propose") else None
    server = build_server(lambda: org, workflow=workflow, person=lambda: "ana")
    try:
        found = questions.answer(case["question"], server, model)
        returned = {
            "text": found.text,
            "tools": found.tools,
            "records": sorted(found.links),
            "found": found.found,
        }
    except (LookupError, ModelError, questions.NoAnswer) as problem:
        error = f"{type(problem).__name__}: {problem}"
    expected = case.get("expected_error") or case["expected_answer"]
    passed = (
        error is not None and expected in error
        if "expected_error" in case
        else error is None and all(_same(returned[k], v) for k, v in expected.items())
    )
    return {
        "suite": case["suite"],
        "case": case["id"],
        "passed": passed,
        "expected": expected,
        "returned": returned,
        "error": error,
        "duration_ms": _since(started),
    }


TOPICS = ("Billing > Finance", "Product > Product support", "Ideas > Product support")


def run_triage(org: SampleOrg, model: Recorded | Live, case: dict) -> dict:
    """What a support case becomes: its topic, its changes, and whether it has a draft."""
    started = time.perf_counter()
    error, returned = None, {}
    topics = [case_triage.Topic.read(line) for line in TOPICS]
    try:
        found = case_triage.propose(org, model, case["case_id"], topics, "en_US")
        comment = found["case"]["comment"]
        returned = {
            "topic": found["reason"].split(":")[0],
            "changes": {change["field"]: change["after"] for change in found["changes"]},
            "draft": "Draft of a reply" in comment,
            "comment": comment,
        }
    except (LookupError, case_triage.NeedsPerson) as problem:
        error = str(problem)
    expected = case.get("expected_error") or case["expected_triage"]
    passed = (
        error is not None and expected in error
        if "expected_error" in case
        else error is None and all(_same(returned[k], v) for k, v in expected.items())
    )
    return {
        "suite": case["suite"],
        "case": case["id"],
        "topic": case.get("topic"),
        "passed": passed,
        "expected": expected,
        "returned": returned,
        "error": error,
        "duration_ms": _since(started),
    }


IDEAL = prospects.Rules(
    activities=("irrigation, drip systems, riego",), countries=("Spain, España",)
)


def run_research(org: SampleOrg, model: Recorded | Live, case: dict) -> dict:
    """What the website of a company says about it, with the pages of the case."""
    started = time.perf_counter()
    error, returned = None, {}
    new = {
        "Table": "Lead",
        "Id": "00Q000000000003AAA",
        "Name": "Northfield",
        "Website": "https://northfield.example",
        "CreatedDate": "2026-12-23T10:00:00.000+0000",
        **dict.fromkeys(("Description", "Country", "City", "NumberOfEmployees")),
    }

    def web(url: str, seconds: float) -> Answer:
        body = case["pages"].get(url)
        return Answer(404 if body is None else 200, body=body or "")

    try:
        rules = replace(IDEAL, **case.get("rules", {}))
        found = prospects.investigate(org, model, new | case.get("record", {}), rules, web)
        changes = found.proposal["changes"] if found.proposal else []
        returned = {
            "score": found.score,
            "changes": {change["field"]: change["after"] for change in changes},
            "said": "\n".join(found.lines),
        }
    except (LookupError, SiteProblem, prospects.LeftOut) as problem:
        error = str(problem)
    expected = case.get("expected_error") or case["expected_research"]
    passed = (
        error is not None and expected in error
        if "expected_error" in case
        else error is None and all(_same(returned[k], v) for k, v in expected.items())
    )
    return {
        "suite": case["suite"],
        "case": case["id"],
        "passed": passed,
        "expected": expected,
        "returned": returned,
        "error": error,
        "duration_ms": _since(started),
    }


class KeptCalls:
    """The table of calls, in memory."""

    def __init__(self, wrong_before: int = 0):
        self._calls, self._wrong = {}, wrong_before

    def get(self, call_id: str) -> phone.Call | None:
        return self._calls.get(call_id)

    def save(self, call: phone.Call) -> None:
        self._calls[call.id] = call.model_copy(deep=True)

    def failed(self, number: str, day: date) -> int:
        self._wrong += 1
        return self._wrong

    def wrong(self, number: str, day: date) -> int:
        return self._wrong


class DownOrg(SampleOrg):
    """Salesforce when it does not answer, or when it answers and saves nothing."""

    def query(self, soql: str):
        raise SalesforceError("503: try later", 503)

    def create(self, table: str, values: dict) -> None:
        raise SalesforceError("503: try later", 503)


class SlowOrg(SampleOrg):
    """Salesforce when it takes longer than a caller can wait."""

    def query(self, soql: str):
        raise httpx.ReadTimeout("6 seconds")


def run_phone(model: Recorded | Live, case: dict) -> dict:
    """One turn of a call, from the state in which the case starts."""
    started = time.perf_counter()
    org = SampleOrg()  # each case can write in its own
    reads = {"reads": DownOrg, "slow": SlowOrg}.get(case.get("down"), lambda: org)()
    writes = DownOrg() if case.get("down") == "writes" else org
    state = dict(case.get("call", {}))
    if name := state.pop("known", None):
        [who] = [
            one
            for one in crm.find_contacts_by_phone(org, state.get("number", ""))
            if one["Name"] == name
        ]
        state["known"] = {
            "id": who["Id"],
            "name": who["Name"],
            "account_id": who["AccountId"],
            "account": who["Account"],
            "owner_id": who["OwnerId"],
            "owner": who["Owner"],
        }
    now = datetime.fromisoformat(case.get("now", "2026-12-28T10:00:00-05:00"))
    call = phone.Call(**{"id": "call-1", "started": now.isoformat(), **state})
    calls = KeptCalls(case.get("wrong_before", 0))
    rules = phone.Rules(**{"stages": TOLD, **case.get("rules", {})})
    line = phone.Line(
        reads, model, calls, rules, lambda one: phone.write(writes, calls.get(one), rules), now
    )
    says = line.turn(call, case["question"])
    made = [
        row
        for table, who in (("Case", "ContactId"), ("Event", "WhoId"))
        for row in org.query(
            f"SELECT Subject, {who} FROM {table} WHERE Description LIKE '%Phone call call-1%'"
        )
    ]
    returned = {
        "says": says,
        "ended": call.ended,
        "known": call.known.name if call.known else None,
        "made": [row["Subject"] for row in made],
        "messages": len(call.messages),
    }
    expected = case["expected_call"]
    return {
        "suite": case["suite"],
        "case": case["id"],
        "passed": all(_same(returned[name], value) for name, value in expected.items()),
        "expected": expected,
        "returned": returned,
        "error": None,
        "duration_ms": _since(started),
    }


def _same(returned: object, expected: object) -> bool:
    """A free text field is right when it contains the words of the case."""
    if isinstance(expected, dict) and "contains" in expected:
        return all(word in str(returned).lower() for word in expected["contains"])
    if isinstance(expected, dict) and isinstance(returned, dict):
        return returned.keys() == expected.keys() and all(
            _same(returned[key], value) for key, value in expected.items()
        )
    return returned == expected


def _since(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def _summary(content: dict) -> dict:
    """The parts of an answer that a case can expect."""
    lists = [value for value in content.values() if isinstance(value, list)]
    records = [record for records in lists for record in records]
    return {
        "ids": [record["Id"] for record in records if "Id" in record],
        "problems": {r["Id"]: r["Problems"] for r in records if "Problems" in r},
        "changes": {r["field"]: r["after"] for r in records if "field" in r},
        "note": content.get("note"),
        "result": content.get("result") if isinstance(content.get("result"), str) else None,
    }


class NobodyDecided:
    """The approval workflow before anyone answers."""

    def start(self, proposal: dict) -> None:
        pass

    def status(self, proposal_id: str) -> str:
        return "in progress"


async def run(cases: Iterable[dict], model: Recorded | Live | None = None) -> list[dict]:
    org, model, results = SampleOrg(), model or Recorded(), []
    records: list[dict] = []
    server = build_server(lambda: org, workflow=NobodyDecided(), model=model)
    with (
        patch.object(crm, "date", _FixedDate),
        patch.object(call_notes, "date", _FixedDate),
        patch.object(telemetry, "_write", records.append),
    ):
        async with Client(server) as client:
            for case in cases:
                records.clear()
                model.case = case["id"]
                if "expected_tool" in case:
                    result = await run_choice(server, client, model, case)
                elif "mail" in case:
                    result = run_email(org, model, case)
                elif case["suite"] == "crm_question":
                    result = await asyncio.to_thread(run_question, org, model, case)
                elif "pages" in case:
                    result = run_research(org, model, case)
                elif case["suite"] == "phone_turn":
                    result = run_phone(model, case)
                elif case["suite"] == "case_triage":
                    result = run_triage(org, model, case)
                else:
                    result = await run_case(client, case)
                results.append(result | _model_run(records))
    return results


def _model_run(records: list[dict]) -> dict:
    """What the case spent on a model, when it called one for real."""
    kept = ("model", "prompt", "input_tokens", "output_tokens", "cost_usd")
    for record in records:
        if record["operation"].startswith("model."):
            return {name: record[name] for name in kept if name in record}
    return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the evals against the sample org")
    parser.add_argument("--case", help="run a single case by id")
    parser.add_argument("--output", type=Path, help="write one JSON line per case")
    live = parser.add_argument_group("with a real model, needs AWS credentials and MODEL_ID")
    live.add_argument("--live", action="store_true", help="call Bedrock")
    live.add_argument("--save-answers", action="store_true", help="replace the recorded answers")
    live.add_argument("--bucket", help="add the results to the history and compare with the last")
    live.add_argument("--commit", help="what is being tested, needed with --bucket")
    live.add_argument("--minimum", type=float, default=0.85, help="lowest share that must pass")
    live.add_argument("--tolerance", type=float, default=0.1, help="how far below the last release")
    live.add_argument("--accept", metavar="KEY", help="make a saved run the baseline, and stop")
    options = parser.parse_args(argv)
    if (options.save_answers or options.bucket) and not (options.live or options.accept):
        parser.error("--save-answers and --bucket need --live")
    if options.save_answers and options.case:
        parser.error("--save-answers replaces the whole file, run every case")
    if (options.bucket or options.accept) and not (
        options.bucket and (options.commit or options.accept)
    ):
        parser.error("--bucket needs --commit, and --accept needs --bucket")
    past = history.History(options.bucket, boto3.client("s3")) if options.bucket else None
    if options.accept:
        past.accept(options.accept)
        return 0

    cases = [c for c in load_cases() if options.case in (None, c["id"])]
    if not cases:
        parser.error(f"no case called {options.case}")
    ran_at = datetime.now(UTC).isoformat(timespec="seconds")
    model = Live(Bedrock.from_env(os.environ, seconds=120)) if options.live else Recorded()
    results = [{"ran_at": ran_at, **result} for result in asyncio.run(run(cases, model))]

    for result in results:
        print(f"{'pass' if result['passed'] else 'FAIL'}  {result['suite']}/{result['case']}")
        if not result["passed"]:
            print(f"      expected {result['expected']}")
            print(f"      returned {result['error'] or result['returned']}")
    for topic in sorted({result["topic"] for result in results if result.get("topic")}):
        right = [result["passed"] for result in results if result.get("topic") == topic]
        print(f"topic {topic}: {sum(right)} of {len(right)}")
    passed = sum(result["passed"] for result in results)
    print(f"{passed} of {len(results)} passed")

    if options.output:
        options.output.write_text("\n".join(json.dumps(result) for result in results) + "\n")
    if options.save_answers:
        model.save()
    if not options.live:
        return 0 if passed == len(results) else 1

    print(f"cost: ${sum(result.get('cost_usd', 0) for result in results):.4f}")
    before = {}
    if past:
        before = past.baseline()
        key = past.add(results, options.commit)
        print(f"saved: {key}")
        if output := os.environ.get("GITHUB_OUTPUT"):
            with open(output, "a") as file:
                file.write(f"results={key}\n")
    # A model can miss a case now and then. The tools cannot.
    asked = {result["suite"] for result in results} & {*prompts.names(), "tool_choice"}
    now = history.rates(results)
    problems = history.judge(
        {suite: now[suite] for suite in asked},
        {suite: rate for suite, rate in before.items() if suite in asked},
        options.minimum,
        options.tolerance,
    )
    problems += [f"{suite} has failures" for suite in now.keys() - asked if now[suite] < 1]
    for problem in problems:
        print(f"not good enough: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
