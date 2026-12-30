"""Run the cases against the sample org and report which ones pass.

    python -m evals.run [--case ID] [--output results.jsonl]

Each case holds a question, the tool call that answers it and what must come back.
The calls go through the MCP server, the same way a client makes them.
"""

import argparse
import asyncio
import json
import time
from collections.abc import Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

from mcp import Client

from salesforce_fde import crm
from salesforce_fde.server import build_server

from .sample_org import SampleOrg

CASES = Path(__file__).parent / "cases"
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
        passed = error is None and all(returned[name] == expected[name] for name in expected)
    return {
        "suite": case["suite"],
        "case": case["id"],
        "passed": passed,
        "expected": expected or case.get("expected_error"),
        "returned": returned,
        "error": error,
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
    }


def _summary(content: dict) -> dict:
    """The parts of an answer that a case can expect."""
    lists = [value for value in content.values() if isinstance(value, list)]
    records = [record for records in lists for record in records]
    return {
        "ids": [record["Id"] for record in records if "Id" in record],
        "problems": {r["Id"]: r["Problems"] for r in records if "Problems" in r},
        "changes": {r["field"]: r["after"] for r in records if "field" in r},
        "result": content.get("result") if isinstance(content.get("result"), str) else None,
    }


class NobodyDecided:
    """The approval workflow before anyone answers."""

    def start(self, proposal: dict) -> None:
        pass

    def status(self, proposal_id: str) -> str:
        return "in progress"


async def run(cases: Iterable[dict]) -> list[dict]:
    org = SampleOrg()
    with patch.object(crm, "date", _FixedDate):
        async with Client(build_server(lambda: org, workflow=NobodyDecided())) as client:
            return [await run_case(client, case) for case in cases]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the evals against the sample org")
    parser.add_argument("--case", help="run a single case by id")
    parser.add_argument("--output", type=Path, help="write one JSON line per case")
    options = parser.parse_args(argv)

    cases = [c for c in load_cases() if options.case in (None, c["id"])]
    if not cases:
        parser.error(f"no case called {options.case}")
    ran_at = datetime.now(UTC).isoformat(timespec="seconds")
    results = asyncio.run(run(cases))

    for result in results:
        print(f"{'pass' if result['passed'] else 'FAIL'}  {result['suite']}/{result['case']}")
        if not result["passed"]:
            print(f"      expected {result['expected']}")
            print(f"      returned {result['error'] or result['returned']}")
    passed = sum(result["passed"] for result in results)
    print(f"{passed} of {len(results)} passed")

    if options.output:
        lines = [json.dumps({"ran_at": ran_at, **result}) for result in results]
        options.output.write_text("\n".join(lines) + "\n")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
