"""One call to a model in Amazon Bedrock, with its record.

The answer always comes as a call to a tool, so the code gets fields and not prose. Bedrock can
also enforce the schema, but compiling a new one takes up to 90 seconds and an assistant is
waiting. The caller checks the fields instead.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from . import telemetry
from .config import ConfigError
from .prompts import Prompt

MAX_TOKENS = 4000


class ModelError(Exception):
    """The model did not give an answer that can be used."""


@dataclass(frozen=True)
class ToolCall:
    name: str
    input: dict


class Model(Protocol):
    def ask(self, name: str, prompt: Prompt, text: str, tools: list[dict]) -> list[ToolCall]:
        """`name` is what the record calls this kind of run."""


@dataclass(frozen=True)
class Bedrock:
    model_id: str
    input_price: float  # US dollars per million tokens
    output_price: float
    effort: str
    client: Any

    @classmethod
    def from_env(cls, env: Mapping[str, str], seconds: float = 24) -> "Bedrock":
        """`seconds` is how long to wait. API Gateway gives up at 30."""
        try:
            return cls(
                env["MODEL_ID"],
                float(env["MODEL_INPUT_PRICE"]),
                float(env["MODEL_OUTPUT_PRICE"]),
                env.get("MODEL_EFFORT", "low"),
                _client(seconds),
            )
        except KeyError as error:
            raise ConfigError(f"Missing environment variables: {error.args[0]}") from None

    def ask(self, name: str, prompt: Prompt, text: str, tools: list[dict]) -> list[ToolCall]:
        with telemetry.operation(
            f"model.{name}",
            model=self.model_id,
            prompt=prompt.id,
            prompt_digest=prompt.digest,
        ) as record:
            try:
                answer = self.client.converse(
                    modelId=self.model_id,
                    system=[{"text": prompt.text}],
                    messages=[{"role": "user", "content": [{"text": text}]}],
                    toolConfig={"tools": [{"toolSpec": tool} for tool in tools]},
                    inferenceConfig={"maxTokens": MAX_TOKENS},
                    outputConfig={"effort": self.effort},
                )
            except ClientError as error:
                raise ModelError(f"Bedrock: {error.response['Error']['Code']}") from error
            except BotoCoreError as error:
                raise ModelError(f"Bedrock: {type(error).__name__}") from error
            usage = answer["usage"]
            record["input_tokens"] = usage["inputTokens"]
            record["output_tokens"] = usage["outputTokens"]
            record["cost_usd"] = self._cost(usage)
            record["stop"] = answer["stopReason"]
            if answer["stopReason"] not in ("tool_use", "end_turn"):
                # Cut off or refused. Half an answer must not become a proposal.
                raise ModelError(f"The model stopped early: {answer['stopReason']}")
            return [
                ToolCall(block["toolUse"]["name"], block["toolUse"]["input"])
                for block in answer["output"]["message"]["content"]
                if "toolUse" in block
            ]

    def _cost(self, usage: dict) -> float:
        paid = usage["inputTokens"] * self.input_price + usage["outputTokens"] * self.output_price
        return round(paid / 1_000_000, 6)


@lru_cache(maxsize=4)
def _client(seconds: float) -> Any:
    # A second try would not fit in the time the caller has.
    limits = Config(connect_timeout=3, read_timeout=seconds, retries={"total_max_attempts": 1})
    return boto3.client("bedrock-runtime", config=limits, region_name=os.environ.get("AWS_REGION"))
