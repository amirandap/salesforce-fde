import asyncio
import json
import re

import boto3
import pytest
from mcp import Client

from evals import models, run
from evals.sample_org import SampleOrg
from salesforce_fde import prompts
from salesforce_fde.customer_email import newest
from salesforce_fde.server import build_server


def test_every_case_passes(capsys):
    assert run.main([]) == 0, capsys.readouterr().out


def test_a_wrong_answer_fails_the_run(monkeypatch, tmp_path):
    case = {**run.load_cases()[0], "expected_ids": ["001000000000099AAA"]}
    monkeypatch.setattr(run, "load_cases", lambda: [case])
    output = tmp_path / "results.jsonl"
    assert run.main(["--output", str(output)]) == 1
    assert json.loads(output.read_text())["passed"] is False


def test_a_case_must_expect_something():
    kinds = ("expected_ids", "expected_problems", "expected_changes", "expected_result")
    kinds += ("expected_tool", "expected_note", "expected_answer", "expected_triage")
    kinds += ("expected_record", "expected_research", "expected_call")
    for case in run.load_cases():
        assert any(kind in case for kind in (*kinds, "expected_error")), case["id"]


def test_every_tool_has_cases():
    server = build_server(SampleOrg, workflow=run.NobodyDecided(), model=models.Recorded())

    async def tools():
        async with Client(server) as client:
            return {tool.name for tool in (await client.list_tools()).tools}

    offered = asyncio.run(tools())
    assert offered == {case["tool"] for case in run.load_cases() if "tool" in case}
    chosen = {case.get("expected_tool") for case in run.load_cases()}
    assert offered <= chosen, "a model is never asked to choose some tool"


def test_every_prompt_has_cases_and_answers():
    suites = {case["suite"] for case in run.load_cases()}
    assert prompts.names() <= suites
    for name in prompts.names():
        saved = json.loads((models.ANSWERS / f"{name}.json").read_text())
        current = prompts.load(name)
        assert (saved["prompt"], saved["prompt_digest"]) == (current.id, current.digest)


def test_answers_to_an_older_prompt_are_not_used():
    recorded = models.Recorded()
    recorded.case = "notes-price-in-thousands"
    with pytest.raises(LookupError, match="record again"):
        recorded.ask("call_notes", prompts.Prompt("call_notes.v1", "edited"), "", [])


class Bedrock:
    """Answers what is recorded, except for the cases it gets wrong."""

    model_id = "test-model"

    def __init__(self, wrong=()):
        self.recorded, self.wrong = models.Recorded(), wrong

    def ask(self, name, prompt, text, tools):
        for case in run.load_cases():
            if name == "call_notes" and f"<notes>\n{case['question']}\n" in text:
                self.recorded.case = case["id"]
            if name == "customer_email" and f"\n{newest(case['question'])}\n</email>" in text:
                self.recorded.case = case["id"]
            if name == case["suite"] == "support_email":
                if f"\n{newest(case['question'])}\n</email>" in text:
                    self.recorded.case = case["id"]
            if name == "deal_note" and case["suite"] == name and case["deal"] in text:
                self.recorded.case = case["id"]
            if name == "crm_question" and text.endswith(f"Question: {case['question']}"):
                if self.recorded.case != case["id"]:
                    self.recorded.case = case["id"]
            if name == "case_triage" and case["suite"] == name and case["question"] in text:
                self.recorded.case = case["id"]
            if name == "prospect_facts" and case["suite"] == name and case["question"] in text:
                self.recorded.case = case["id"]
            if name == "phone_turn" and text.endswith(f"caller: {case['question']}\n</call>"):
                self.recorded.case = case["id"]
            if name == "tool_choice" and text.endswith(case["question"]):
                self.recorded.case = case["id"]
        if self.recorded.case in self.wrong:
            return []
        return self.recorded.ask(name, prompt, text, tools)


@pytest.fixture
def live(aws, monkeypatch):
    boto3.client("s3").create_bucket(Bucket="evals")

    def start(*wrong, extra=()):
        monkeypatch.setattr(run.Bedrock, "from_env", lambda env, seconds: Bedrock(wrong))
        return run.main(["--live", "--bucket", "evals", "--commit", "abc1234", *extra])

    return start


def saved_runs():
    found = boto3.client("s3").list_objects_v2(Bucket="evals", Prefix="results/")
    return [entry["Key"] for entry in found["Contents"]]


def test_a_live_run_is_saved_for_athena(live, capsys):
    assert live() == 0, capsys.readouterr().out
    [key] = saved_runs()
    assert re.fullmatch(r"results/day=\d{4}-\d\d-\d\d/\d{6}-abc1234\.jsonl", key)
    body = boto3.client("s3").get_object(Bucket="evals", Key=key)["Body"].read().decode()
    rows = [json.loads(line) for line in body.splitlines()]
    assert len(rows) == len(run.load_cases())
    assert {row["commit_id"] for row in rows} == {"abc1234"}
    assert not any(isinstance(value, dict | list) for row in rows for value in row.values())


def test_a_release_must_not_do_worse_than_the_last_one(live, capsys):
    assert live(extra=["--minimum", "0.5", "--tolerance", "0.05"]) == 0
    assert run.main(["--bucket", "evals", "--accept", saved_runs()[0]]) == 0
    capsys.readouterr()
    assert live("choose-prepare", extra=["--minimum", "0.5", "--tolerance", "0.05"]) == 1
    assert "tool_choice passed 92% and needs 95%" in capsys.readouterr().out
    assert live("choose-prepare", extra=["--minimum", "0.5", "--tolerance", "0.2"]) == 0


def test_new_answers_replace_the_recorded_ones(live, monkeypatch, tmp_path):
    save = models.Live.save
    monkeypatch.setattr(models.Live, "save", lambda self: save(self, tmp_path))
    assert live(extra=["--save-answers"]) == 0
    for name in (*prompts.names(), "tool_choice"):
        new = json.loads((tmp_path / f"{name}.json").read_text())
        old = json.loads((models.ANSWERS / f"{name}.json").read_text())
        assert new == {**old, "model": "test-model"}


@pytest.mark.parametrize(
    "arguments",
    [["--bucket", "b"], ["--save-answers"], ["--live", "--bucket", "b"], ["--accept", "k"]],
)
def test_options_that_need_each_other(arguments):
    with pytest.raises(SystemExit):
        run.main(arguments)


def test_repeated_case_ids_are_rejected(tmp_path):
    (tmp_path / "a.jsonl").write_text('{"id": "x"}\n{"id": "x"}\n')
    with pytest.raises(ValueError, match="Repeated case ids: x"):
        run.load_cases(tmp_path)


def test_sample_org_only_answers_selects():
    with pytest.raises(ValueError, match="Not a SELECT"):
        list(SampleOrg().query("DELETE FROM Account"))
