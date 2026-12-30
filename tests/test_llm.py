import json

import boto3
import pytest
from botocore.exceptions import ReadTimeoutError
from botocore.stub import Stubber

from salesforce_fde.config import ConfigError
from salesforce_fde.llm import Bedrock, ModelError, ToolCall
from salesforce_fde.prompts import Prompt

PROMPT = Prompt("call_notes.v1", "Read the notes")
TOOL = {"name": "record_changes", "description": "Record", "inputSchema": {"json": {}}}


@pytest.fixture
def bedrock(aws, monkeypatch):
    monkeypatch.setenv("METRICS_NAMESPACE", "test")
    client = boto3.client("bedrock-runtime")
    with Stubber(client) as stub:
        yield Bedrock("us.example.model", 4.0, 20.0, "low", client), stub


def answer(stop="tool_use"):
    used = {"toolUse": {"toolUseId": "1", "name": "record_changes", "input": {"changes": []}}}
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": "Elena said"}, used]}},
        "stopReason": stop,
        "usage": {"inputTokens": 1500, "outputTokens": 100, "totalTokens": 1600},
        "metrics": {"latencyMs": 900},
    }


def test_the_request_and_its_record(bedrock, capsys):
    model, stub = bedrock
    expected = {
        "modelId": "us.example.model",
        "system": [{"text": "Read the notes"}],
        "messages": [{"role": "user", "content": [{"text": "Elena agreed"}]}],
        "toolConfig": {"tools": [{"toolSpec": TOOL}]},
        "inferenceConfig": {"maxTokens": 4000},
        "outputConfig": {"effort": "low"},
    }
    stub.add_response("converse", answer(), expected)
    calls = model.ask("call_notes", PROMPT, "Elena agreed", [TOOL])
    assert calls == [ToolCall("record_changes", {"changes": []})]
    out = capsys.readouterr().out
    record = json.loads(out)
    assert (record["operation"], record["prompt"]) == ("model.call_notes", "call_notes.v1")
    assert (record["input_tokens"], record["output_tokens"]) == (1500, 100)
    assert record["cost_usd"] == 0.008
    assert "Elena" not in out and "Read the notes" not in out


@pytest.mark.parametrize("stop", ["max_tokens", "content_filtered", "guardrail_intervened"])
def test_half_an_answer_is_an_error_that_still_counts_its_cost(bedrock, capsys, stop):
    model, stub = bedrock
    stub.add_response("converse", answer(stop))
    with pytest.raises(ModelError, match=stop):
        model.ask("call_notes", PROMPT, "x", [TOOL])
    record = json.loads(capsys.readouterr().out)
    assert (record["errors"], record["cost_usd"]) == (1, 0.008)


def test_errors_of_the_service_have_one_name(bedrock, monkeypatch):
    model, stub = bedrock
    stub.add_client_error("converse", "ThrottlingException", "arn:aws:bedrock:private")
    with pytest.raises(ModelError) as error:
        model.ask("call_notes", PROMPT, "x", [TOOL])
    assert str(error.value) == "Bedrock: ThrottlingException"

    def late(**_):
        raise ReadTimeoutError(endpoint_url="https://bedrock")

    monkeypatch.setattr(model.client, "converse", late)
    with pytest.raises(ModelError, match="Bedrock: ReadTimeoutError"):
        model.ask("call_notes", PROMPT, "x", [TOOL])


def test_settings_come_from_the_environment(aws):
    env = {"MODEL_ID": "m", "MODEL_INPUT_PRICE": "4", "MODEL_OUTPUT_PRICE": "20"}
    model = Bedrock.from_env(env)
    assert (model.model_id, model.output_price, model.effort) == ("m", 20.0, "low")
    # One try that ends before API Gateway gives up.
    limits = model.client.meta.config
    assert limits.read_timeout + limits.connect_timeout < 28
    assert limits.retries["total_max_attempts"] == 1
    with pytest.raises(ConfigError, match="MODEL_ID"):
        Bedrock.from_env({})
