"""Where the answers of the model come from when the cases run.

Recorded answers cost nothing and never change, so every pull request can use them. They test
what this project does with an answer. Only a live run tests the model and the prompt.
"""

import json
from dataclasses import asdict
from pathlib import Path

from salesforce_fde.llm import Bedrock, ToolCall
from salesforce_fde.prompts import Prompt

ANSWERS = Path(__file__).parent / "answers"

STEPS = {"crm_question"}  # one call after another, and each one sees the results so far


class Recorded:
    """Answers by kind of run and case. `case` is set before each one."""

    def __init__(self, folder: Path = ANSWERS):
        self._folder, self._case, self._step = folder, "", 0

    @property
    def case(self) -> str:
        return self._case

    @case.setter
    def case(self, name: str) -> None:
        self._case, self._step = name, 0

    def ask(self, name: str, prompt: Prompt, text: str, tools: list[dict]) -> list[ToolCall]:
        saved = json.loads((self._folder / f"{name}.json").read_text())
        if (saved["prompt"], saved["prompt_digest"]) != (prompt.id, prompt.digest):
            raise LookupError(f"The answers in {name}.json are for {saved['prompt']}, record again")
        if self.case not in saved["answers"]:
            raise LookupError(f"No recorded answer for {self.case}")
        calls = [ToolCall(**call) for call in saved["answers"][self.case]]
        if name not in STEPS:
            return calls
        self._step += 1
        return calls[self._step - 1 : self._step]


class Live:
    """Calls Bedrock and keeps what it answers."""

    case = ""

    def __init__(self, bedrock: Bedrock):
        self._bedrock = bedrock
        self._answers: dict[str, dict] = {}

    def ask(self, name: str, prompt: Prompt, text: str, tools: list[dict]) -> list[ToolCall]:
        calls = self._bedrock.ask(name, prompt, text, tools)
        kept = self._answers.setdefault(
            name,
            {
                "model": self._bedrock.model_id,
                "prompt": prompt.id,
                "prompt_digest": prompt.digest,
                "answers": {},
            },
        )
        before = kept["answers"].get(self.case, []) if name in STEPS else []
        kept["answers"][self.case] = before + [asdict(call) for call in calls]
        return calls

    def save(self, folder: Path = ANSWERS) -> None:
        for name, answers in self._answers.items():
            (folder / f"{name}.json").write_text(json.dumps(answers, indent=2) + "\n")
