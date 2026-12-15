"""Vollständiger Projektdurchlauf über die echten Einstiegspunkte (CLI-Hooks, Gate, DuckDB).

Nur Ollama ist ersetzt: ein lokaler HTTP-Server spricht /api/tags und /api/generate, sodass auch
der echte HTTP-Transport durchlaufen wird.
"""

import io
import json
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from heimdall import contract, plan
from heimdall.cli import main
from tests.fakes import CODER, edit, git, make_project

REVIEW_PASS = {"verdict": "PASS", "findings": [], "summary": "ok"}


class OllamaStub:
    def __init__(self) -> None:
        self.coder: list[dict[str, Any]] = []
        self.review: list[dict[str, Any]] = []
        self.prompts: list[str] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, data: dict[str, Any]) -> None:
                body = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._send({"models": [{"name": CODER}, {"name": "qwen2.5:3b"}]})

            def do_POST(self) -> None:
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.prompts.append(payload["prompt"])
                queue = stub.coder if "edits" in payload["format"]["properties"] else stub.review
                answer = queue.pop(0)
                self._send(
                    {"response": json.dumps(answer), "prompt_eval_count": 200, "eval_count": 50}
                )

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def ollama() -> Iterator[OllamaStub]:
    stub = OllamaStub()
    yield stub
    stub.server.shutdown()
    stub.server.server_close()


class Harness:
    """Ruft Heimdall so auf, wie es Claude Code und der Nutzer tun."""

    def __init__(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.root = root
        self.transcript = root / ".heimdall" / "session.jsonl"
        self._monkeypatch = monkeypatch
        self._capsys = capsys
        self._message = 0

    def cli(self, *args: str, stdin: str = "") -> tuple[int, str]:
        self._monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        self._capsys.readouterr()
        code = main(["--root", str(self.root), *args])
        return code, self._capsys.readouterr().out.strip()

    def hook(self, name: str, **payload: Any) -> dict[str, Any]:
        base = {"session_id": "e2e", "cwd": str(self.root), "transcript_path": str(self.transcript)}
        code, out = self.cli("hook", name, stdin=json.dumps({**base, **payload}))
        assert code == 0
        return dict(json.loads(out)) if out else {}

    def use_tokens(self, tokens: int) -> None:
        self._message += 1
        entry = {
            "type": "assistant",
            "timestamp": datetime.now(UTC).isoformat(),
            "message": {"id": f"m{self._message}", "usage": {"output_tokens": tokens}},
        }
        self.transcript.parent.mkdir(exist_ok=True)
        with self.transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    def edit_hook(self, name: str, content: str) -> dict[str, Any]:
        (self.root / name).write_text(content, encoding="utf-8")
        tool_input = {"file_path": str(self.root / name), "content": content}
        return self.hook(
            "post-tool-use",
            hook_event_name="PostToolUse",
            tool_name="Write",
            tool_input=tool_input,
            tool_response={},
        )


def test_full_project_run(
    tmp_path: Path,
    ollama: OllamaStub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(
        tmp_path,
        "budget = { limit_5h = 100000, weekly_token_limit = 400000, pace_factor = 100 }\n"
        f"ollama = {{ endpoint = '{ollama.url}', fast_model = 'qwen2.5:3b' }}\n"
        "gate.min_changed_lines = 2\n",
    )
    h = Harness(tmp_path, monkeypatch, capsys)

    # --- Phase 0: Installation und gelockter Plan -----------------------------------------
    assert h.cli("install")[0] == 0
    phases = [
        plan.PlanPhase(name="Addition", acceptance=["add liefert die Summe"]),
        plan.PlanPhase(name="Multiplikation", acceptance=["mul liefert das Produkt"]),
    ]
    spec = plan.PlanSpec(
        goal="Rechner", stack=["Python 3.13"], gate_commands=["check"], phases=phases
    )
    plan.lock(tmp_path, spec)
    assert plan.lock_state(plan.read(tmp_path)) == "gelockt"

    # --- Phase 1 (grün): Hook-Zyklus bis REVIEW_READY --------------------------------------
    h.cli("state", "phase", "Phase 1 – Addition")
    h.use_tokens(5_000)
    assert h.hook("user-prompt-submit") == {}  # grün: kein Routing-Hinweis

    h.edit_hook("calc.py", "def add(a, b):\n    return a * b\n")
    red = h.hook("stop", hook_event_name="Stop")
    assert red["decision"] == "block" and "add is wrong" in red["reason"]

    h.edit_hook("calc.py", "def add(a, b):\n    return a + b\n")
    assert "REVIEW_READY" in h.hook("stop", hook_event_name="Stop")["systemMessage"]
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "feat: phase 1")

    # --- Phase 2: Budget kippt, hybrid_auto lenkt auf lokal --------------------------------
    h.cli("state", "phase", "Phase 2 – Multiplikation")
    h.use_tokens(75_000)  # 80 % des 5h-Fensters
    hint = h.hook("user-prompt-submit")["hookSpecificOutput"]["additionalContext"]
    assert "GELB" in hint and "heimdall delegate" in hint

    assert h.cli("budget", "set", "--weekly-used", "95%")[0] == 0
    status = json.loads(h.cli("--json", "budget")[1])
    assert (status["level"], status["weekly"]["level"]) == ("yellow", "red")
    assert (status["effective_status"], status["max_parallel_agents"]) == ("red", 0)
    assert json.loads(h.cli("--json", "status")[1])["routing"]["target"] == "local"

    mul = "\n\ndef mul(a, b):\n    return a * b\n"
    ollama.coder = [
        edit("calc.py", "return a + b\n", "return a - b\n" + mul),  # rot → Retry
        edit("calc.py", "return a - b\n", "return a + b\n", "mul ergänzt"),
    ]
    code, report = h.cli("delegate", "--task", "add mul(a, b)", "--files", "calc.py")
    checked = contract.check(report)
    assert code == 0 and checked.valid and checked.files == ["calc.py"] and len(report) <= 1200
    assert "nach 2 Versuch(en)" in report
    assert "Python 3.13" in ollama.prompts[0] and "add is wrong" in ollama.prompts[1]
    assert "def mul" in (tmp_path / "calc.py").read_text()

    ollama.review = [REVIEW_PASS]
    code, verdict = h.cli("--json", "review", "--local")
    assert code == 0 and json.loads(verdict)["verdict"] == "PASS"
    assert "mul liefert das Produkt" in ollama.prompts[-1] and "+def mul" in ollama.prompts[-1]
    assert h.cli("gate")[1].startswith("REVIEW_READY")

    # --- Loop, Recovery und Rollover ------------------------------------------------------
    failure = {
        "hook_event_name": "PostToolUseFailure",
        "tool_name": "Bash",
        "tool_input": {"command": "pytest"},
        "error": "KeyError: 'x'",
    }
    assert h.hook("post-tool-use", **failure) == {}
    blocked = h.hook("post-tool-use", **failure)
    assert blocked["continue"] is False and "LoopGuard" in blocked["stopReason"]
    blockers = json.loads(h.cli("--json", "state", "show")[1])["blockers"]
    assert len(blockers) == 1

    assert h.cli("loop", "progress", "--session", "e2e")[0] == 0
    assert h.cli("state", "resolve", str(blockers[0]["id"]))[0] == 0
    assert h.hook("post-tool-use", **failure) == {}  # Serie beginnt von vorn

    assert h.cli("rollover", "--next", "Phase 3 planen")[0] == 0
    handoff = (tmp_path / ".heimdall" / "handoff.md").read_text(encoding="utf-8")
    assert len(handoff) <= 2500
    for expected in (
        "Phase 2 – Multiplikation",
        "calc.py",
        "REVIEW_READY",
        "Ampel: ROT",
        "Woche: ROT",
        "Phase 3 planen",
    ):
        assert expected in handoff

    stats = json.loads(h.cli("--json", "stats")[1])
    assert stats["local_runs"] == {"delegate done": 1, "review PASS": 1}
    assert stats["local_tokens"] == 750 and stats["loops_detected"] == 1
