"""Gemeinsame Attrappen für Ollama und Projekt-Setups."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from heimdall.config import HeimdallConfig, load_config

CODER = "qwen2.5-coder:7b"


def tags(*names: str) -> Any:
    def fetch(url: str, timeout: float) -> dict[str, Any]:
        return {"models": [{"name": n} for n in names]}

    return fetch


def offline(url: str, timeout: float) -> dict[str, Any]:
    raise ConnectionRefusedError("nope")


class FakeOllama:
    """Transport, der vorbereitete Antworten der Reihe nach liefert (die letzte bleibt)."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.payloads: list[dict[str, Any]] = []

    def __call__(self, url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        assert url == "http://127.0.0.1:11434/api/generate"
        self.payloads.append(payload)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return {"response": text, "prompt_eval_count": 100, "eval_count": 20}


def edit(path: str, search: str, replace: str, *summary: str) -> dict[str, Any]:
    return {
        "edits": [{"path": path, "search": search, "replace": replace}],
        "summary": list(summary) or ["changed it"],
    }


def git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", *identity, *args], cwd=root, check=True, capture_output=True)


# Build-Gate des Testprojekts: calc.py muss importierbar sein und add(2, 3) == 5 liefern.
CHECK = "import calc; assert calc.add(2, 3) == 5, 'add is wrong'"


def make_project(root: Path, extra: str = "") -> HeimdallConfig:
    command = json.dumps([sys.executable, "-B", "-c", CHECK])
    (root / "pyproject.toml").write_text(
        "[tool.heimdall]\n" + extra + f"\n[tool.heimdall.gate.build_commands]\ncheck = {command}\n",
        encoding="utf-8",
    )
    (root / ".heimdall").mkdir(exist_ok=True)  # eingerichtetes Projekt
    (root / ".gitignore").write_text(".heimdall/\n", encoding="utf-8")
    (root / "calc.py").write_bytes(b"def add(a, b):\n    return a - b\n")
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-qm", "init")
    return load_config(root)
