"""The instructions given to a model, one file per version: call_notes.v1.md, call_notes.v2.md.

A version that was released never changes. To improve a prompt, add the next number. Each run
records the version it used, so results and approvals can be compared between versions.
"""

import hashlib
from dataclasses import dataclass
from importlib.resources import files


@dataclass(frozen=True)
class Prompt:
    id: str
    text: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()[:12]


def load(name: str) -> Prompt:
    """The newest version."""
    return Prompt(*max(_versions(name), key=lambda found: _number(found[0])))


def names() -> set[str]:
    return {file.name.split(".")[0] for file in _files()}


def _versions(name: str) -> list[tuple[str, str]]:
    found = [
        (file.name.removesuffix(".md"), file.read_text(encoding="utf-8").strip())
        for file in _files()
        if file.name.startswith(f"{name}.v")
    ]
    if not found:
        raise LookupError(f"No prompt called {name}")
    return found


def _files() -> list:
    return [file for file in files(__name__).iterdir() if file.name.endswith(".md")]


def _number(prompt_id: str) -> int:
    return int(prompt_id.rpartition(".v")[2])
