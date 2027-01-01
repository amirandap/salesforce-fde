"""What can be checked about Temporal without a server."""

import asyncio
import json
from pathlib import Path

import pytest

temporal = pytest.importorskip("salesforce_fde.temporal.client")
from starlette.testclient import TestClient  # noqa: E402
from temporalio.client import WorkflowHistory  # noqa: E402
from temporalio.worker import Replayer  # noqa: E402

from salesforce_fde import cli  # noqa: E402
from salesforce_fde.aws import operating_settings  # noqa: E402
from salesforce_fde.config import ConfigError  # noqa: E402
from salesforce_fde.engine import engine  # noqa: E402
from salesforce_fde.temporal import gateway, workflows  # noqa: E402

from .test_engines import KEY  # noqa: E402

HISTORIES = Path(__file__).parent / "histories"


@pytest.mark.parametrize("name", sorted(path.stem for path in HISTORIES.glob("*.json")))
def test_runs_that_are_waiting_survive_this_version(name):
    """A failure here means that `workflows.py` needs workflow.patched."""
    saved = (HISTORIES / f"{name}.json").read_text()
    replayer = Replayer(
        workflows=[workflows.Approval, workflows.Job], data_converter=temporal.converter(KEY)
    )
    asyncio.run(replayer.replay_workflow(WorkflowHistory.from_json(name, saved)))


def test_what_was_saved_with_another_key_says_so():
    async def swap():
        [sealed] = await temporal.converter(KEY).encode([{"amount": 5}])
        assert b"amount" not in sealed.SerializeToString()
        assert await temporal.converter(KEY).decode([sealed]) == [{"amount": 5}]
        await temporal.converter("00" * 32).decode([sealed])

    with pytest.raises(ConfigError, match="not the key"):
        asyncio.run(swap())


@pytest.mark.parametrize("key", ["", "short", "zz" * 32])
def test_the_key_has_to_be_a_key(key):
    with pytest.raises(ConfigError, match="64 hexadecimal"):
        temporal.converter(key)


@pytest.mark.parametrize("path", ["/slack/actions", "/slack/events"])
def test_the_gateway_only_listens_to_slack(monkeypatch, path):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "secret")
    client = TestClient(gateway.app())
    signed = {"x-slack-signature": "v0=guess", "x-slack-request-timestamp": "1"}
    assert client.post(path, content="x").status_code == 401
    assert client.post(path, content="x", headers=signed).status_code == 401
    assert client.post(path, content=b"\xff", headers=signed).status_code == 400
    assert client.post(path, content="x" * 200_001, headers=signed).status_code == 413
    assert client.get(path).status_code == 405


def test_settings_from_a_file(aws, tmp_path, capsys):
    file = tmp_path / "team.json"
    file.write_text(json.dumps({"briefs_enabled": True}))
    assert cli.main(["settings", str(file)]) == 1
    assert "briefs_channel" in capsys.readouterr().err
    file.write_text(json.dumps({"briefs_enabled": True, "briefs_channel": "C0MEETINGS"}))
    assert cli.main(["settings", str(file)]) == 0
    assert operating_settings().current().briefs_channel == "C0MEETINGS"


def test_an_unknown_engine_is_refused(monkeypatch):
    monkeypatch.setenv("WORKFLOW_ENGINE", "airflow")
    with pytest.raises(ConfigError, match="aws or temporal"):
        engine()
