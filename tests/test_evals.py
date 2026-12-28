import json

import pytest

from evals import run
from evals.sample_org import SampleOrg


def test_every_case_passes(capsys):
    assert run.main([]) == 0, capsys.readouterr().out


def test_a_wrong_answer_fails_the_run(monkeypatch, tmp_path):
    case = {**run.load_cases()[0], "expected_ids": ["001000000000099AAA"]}
    monkeypatch.setattr(run, "load_cases", lambda: [case])
    output = tmp_path / "results.jsonl"
    assert run.main(["--output", str(output)]) == 1
    assert json.loads(output.read_text())["passed"] is False


def test_repeated_case_ids_are_rejected(tmp_path):
    (tmp_path / "a.jsonl").write_text('{"id": "x"}\n{"id": "x"}\n')
    with pytest.raises(ValueError, match="Repeated case ids: x"):
        run.load_cases(tmp_path)


def test_sample_org_only_answers_selects():
    with pytest.raises(ValueError, match="Not a SELECT"):
        list(SampleOrg().query("DELETE FROM Account"))
