import json

import pytest

from salesforce_fde import telemetry


@pytest.fixture
def lines(monkeypatch, capsys):
    monkeypatch.setenv("METRICS_NAMESPACE", "test")
    monkeypatch.setenv("_X_AMZN_TRACE_ID", "Root=1-abc;Parent=2;Sampled=1")
    return lambda: [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_one_record_per_operation(lines):
    with telemetry.operation("tool.search_accounts") as record:
        with telemetry.timed("salesforce"):
            pass
        record["returned"] = 3
    [line] = lines()
    assert (line["operation"], line["outcome"], line["errors"]) == ("tool.search_accounts", "ok", 0)
    assert (line["salesforce_calls"], line["returned"], line["trace_id"]) == (1, 3, "1-abc")
    [metrics] = line["_aws"]["CloudWatchMetrics"]
    assert all(metric["Name"] in line for metric in metrics["Metrics"])


def test_an_error_is_counted_without_its_text(lines):
    with pytest.raises(ValueError), telemetry.operation("job.meeting_brief"):
        raise ValueError("Elena Voss has no email")
    [line] = lines()
    assert (line["outcome"], line["error"], line["errors"]) == ("error", "ValueError", 1)
    assert "Elena" not in json.dumps(line)


def test_silent_unless_asked(capsys):
    with telemetry.operation("x"):
        pass
    assert capsys.readouterr().out == ""
