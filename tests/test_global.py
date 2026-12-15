"""Phase 8: ein Plugin für alle Projekte – ohne Einrichtung und ohne Spuren im Projekt."""

import io
import json
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from heimdall import budgetdb
from heimdall.cli import main
from heimdall.config import find_root, is_project, load_config
from heimdall.db import connect, utc_now
from heimdall.initconfig import init_config
from heimdall.service import open_session, rollover
from heimdall.state import BudgetLedger
from heimdall.transcript import latest_context
from tests.fakes import git, make_project, tags

LIMITS = "[budget]\nlimit_5h = 1000\nweekly_token_limit = 10000\n"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    path = tmp_path / "Mein Projekt"
    path.mkdir()
    return path


def _entry(mid: str, tokens: int) -> str:
    usage = {"input_tokens": tokens}
    stamp = utc_now().isoformat() + "Z"
    message = {"id": mid, "usage": usage}
    return json.dumps({"type": "assistant", "timestamp": stamp, "message": message}) + "\n"


def _hook(
    monkeypatch: pytest.MonkeyPatch, command: str, cwd: Path, event: str = "", **extra: Any
) -> int:
    payload = {"hook_event_name": event, "session_id": "s", "cwd": str(cwd), **extra}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    return main(["hook", command])


def _files(root: Path) -> set[str]:
    return {
        p.relative_to(root).as_posix() for p in root.rglob("*") if ".git" not in p.parts[:-1]
    } - {".git"}


@pytest.mark.parametrize("kind", ["leer", "git", "git-python", "kein-git"])
def test_hooks_leave_no_trace_in_unmanaged_folders(
    kind: str,
    folder: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if kind != "leer":
        (folder / "a.py").write_text("x = 1\n" * 50, encoding="utf-8")
    if kind == "git-python":
        # Ein fremdes Repo darf über seine Config keine Befehle im Stop-Hook ausführen.
        command = json.dumps([sys.executable, "-c", "open('pwned', 'w').close()"])
        (folder / "pyproject.toml").write_text(
            f"[tool.heimdall.gate.build_commands]\nx = {command}\n", encoding="utf-8"
        )
    if kind.startswith("git"):
        git(folder, "init", "-q")
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_entry("m1", 500), encoding="utf-8")
    before = _files(folder)

    common = {"transcript_path": str(transcript)}
    failure = {"tool_name": "Bash", "tool_input": {"command": "make"}, "error": "boom"}
    edit = {"tool_name": "Edit", "tool_input": {"file_path": "a.py", "old_string": "x"}}
    bash = {"tool_name": "Bash", "tool_response": {"stdout": "zeile\n" * 500, "stderr": ""}}
    assert _hook(monkeypatch, "user-prompt-submit", folder, "UserPromptSubmit", **common) == 0
    assert _hook(monkeypatch, "post-tool-use", folder, "PostToolUse", **edit) == 0
    assert _hook(monkeypatch, "post-tool-use", folder, "PostToolUse", **bash) == 0
    for _ in range(2):
        assert _hook(monkeypatch, "post-tool-use", folder, "PostToolUseFailure", **failure) == 0
    assert _hook(monkeypatch, "stop", folder, "Stop", **common) == 0

    assert _files(folder) == before
    out, err = capsys.readouterr()
    assert err == ""
    trimmed, blocked = (json.loads(line) for line in out.strip().splitlines()[-2:])
    assert len(trimmed["hookSpecificOutput"]["updatedToolOutput"]["stdout"]) < 1000
    assert blocked["continue"] is False and "STATE.md" not in blocked["stopReason"]


def test_stop_hook_in_managed_folder_without_git(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (folder / ".heimdall").mkdir()
    assert _hook(monkeypatch, "stop", folder, "Stop") == 0
    assert capsys.readouterr() == ("", "")


def test_managed_project_still_runs_gate(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = make_project(folder)
    (cfg.root / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
    assert _hook(monkeypatch, "stop", folder, "Stop") == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "block"


def test_two_projects_share_one_budget(
    tmp_path: Path, heimdall_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (heimdall_home / "config.toml").write_text(LIMITS, encoding="utf-8")
    roots = [tmp_path / "a", tmp_path / "b"]
    for i, root in enumerate(roots):
        root.mkdir()
        transcript = tmp_path / f"{i}.jsonl"
        # „gemeinsam“ steht in beiden Transkripten und darf nur einmal zählen.
        transcript.write_text(_entry(f"m{i}", 400) + _entry("gemeinsam", 150), encoding="utf-8")
        for _ in range(2):  # wiederholte Hooks buchen nichts doppelt
            payload = {"session_id": f"s{i}", "transcript_path": str(transcript)}
            assert (
                _hook(monkeypatch, "user-prompt-submit", root, "UserPromptSubmit", **payload) == 0
            )
    for i, root in enumerate(roots):
        cfg = load_config(root)
        with open_session(cfg) as s:
            status = s.ledger.status()
            context = latest_context(s.ledger.con, cfg.slug)
        assert (status.window_tokens, status.effective_status) == (950, "red")
        assert context is not None and context.session == f"s{i}"


def test_loopguard_is_separate_per_project(tmp_path: Path) -> None:
    record = ["loop", "record", "--tool", "T", "--error", "e"]
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        assert main(["--root", str(tmp_path / name), *record]) == 0
    assert main(["--root", str(tmp_path / "a"), *record]) == 2


def test_config_precedence(folder: Path, heimdall_home: Path) -> None:
    (heimdall_home / "config.toml").write_text(
        "loop_threshold = 3\n[budget]\nlimit_5h = 1\nwarn_pct = 0.5\n", encoding="utf-8"
    )
    assert load_config(folder).loop_threshold == 3
    (folder / "pyproject.toml").write_text(
        "[tool.heimdall.budget]\nlimit_5h = 2\n", encoding="utf-8"
    )
    assert load_config(folder).budget.limit_5h == 2
    (folder / ".heimdall").mkdir()
    (folder / ".heimdall" / "config.toml").write_text("loop_threshold = 4\n", encoding="utf-8")
    cfg = load_config(folder)
    assert (cfg.loop_threshold, cfg.budget.limit_5h, cfg.budget.warn_pct) == (4, 2, 0.5)


def test_broken_foreign_pyproject_is_ignored(folder: Path) -> None:
    (folder / "pyproject.toml").write_text("[kaputt", encoding="utf-8")
    assert load_config(folder).loop_threshold == 2
    (folder / ".heimdall").mkdir()
    with pytest.raises(ValueError):
        load_config(folder)


def test_global_folder_does_not_make_home_a_project(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (folder / ".heimdall").mkdir()
    assert is_project(folder)
    monkeypatch.setenv("HEIMDALL_HOME", str(folder / ".heimdall"))
    assert not is_project(folder)
    monkeypatch.setenv("HEIMDALL_HOME", str(folder / "woanders"))
    assert is_project(folder)
    monkeypatch.setattr(Path, "home", lambda: folder)  # trotz HEIMDALL_HOME kein Projekt
    assert not is_project(folder)


def test_find_root_uses_git_without_pyproject(folder: Path) -> None:
    sub = folder / "src" / "x"
    sub.mkdir(parents=True)
    (folder / ".git").mkdir()
    assert find_root(sub) == folder.resolve()


def test_rollover_without_setup_is_stored_globally(
    folder: Path,
    tmp_path: Path,
    heimdall_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_entry("m", 200_000), encoding="utf-8")
    extra = {"transcript_path": str(transcript)}
    assert _hook(monkeypatch, "user-prompt-submit", folder, "UserPromptSubmit", **extra) == 0
    cfg = load_config(folder)
    advice = json.loads(capsys.readouterr().out)["systemMessage"]
    assert cfg.handoff_file.as_posix() in advice and "uv run" not in advice

    text = rollover(cfg, next_step="weiter")
    assert cfg.handoff_file.parent == heimdall_home / "handoffs"
    assert cfg.handoff_file.read_text(encoding="utf-8") == text
    assert _files(folder) == set()


def test_usage_of_older_versions_is_adopted_once(folder: Path) -> None:
    cfg = make_project(folder)
    old = connect(cfg.db_file)
    ledger = BudgetLedger(old)
    ledger.add(100, "transcript")
    ledger.calibrate("5h", 700)
    ledger.add(50, "transcript")
    ledger.add(999, "transcript", ts=utc_now() - timedelta(days=30))
    old.execute(
        "INSERT INTO booked_messages (message_id, session, input, booked) VALUES ('m', 's', 50, ?)",
        [utc_now()],
    )
    old.close()
    for _ in range(2):
        with open_session(cfg) as s:
            assert s.ledger.status().window_tokens == 750
            rows = s.ledger.con.execute("SELECT message_id FROM booked_messages").fetchall()
            assert rows == [("m",)]
    with open_session(cfg) as s:  # eine noch laufende ältere Version bucht weiter lokal
        BudgetLedger(s.con).add(25, "transcript")
    with open_session(cfg) as s:
        assert s.ledger.status().window_tokens == 775


def test_moved_project_is_not_adopted_twice(tmp_path: Path) -> None:
    (tmp_path / "alt" / ".heimdall").mkdir(parents=True)
    old = connect(tmp_path / "alt" / ".heimdall" / "heimdall.duckdb")
    BudgetLedger(old).add(100, "transcript")
    old.close()
    with open_session(load_config(tmp_path / "alt")) as s:
        assert s.ledger.status().window_tokens == 100
    (tmp_path / "alt").rename(tmp_path / "neu")
    with open_session(load_config(tmp_path / "neu")) as s:
        assert s.ledger.status().window_tokens == 100


def test_locked_budget_is_skipped_and_booked_later(
    folder: Path,
    tmp_path: Path,
    heimdall_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_entry("m", 300), encoding="utf-8")
    extra = {"transcript_path": str(transcript)}
    code = (
        "import duckdb, sys; c = duckdb.connect(sys.argv[1]);"
        "print('offen', flush=True); sys.stdin.read()"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code, str(heimdall_home / "heimdall.duckdb")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "offen"
        monkeypatch.setattr(budgetdb, "RETRIES", 3)
        started = time.monotonic()
        assert _hook(monkeypatch, "user-prompt-submit", folder, "UserPromptSubmit", **extra) == 0
        assert _hook(monkeypatch, "stop", folder, "Stop", **extra) == 0
        assert time.monotonic() - started < 3
        assert capsys.readouterr() == ("", "")
    finally:
        holder.communicate("")
    assert _hook(monkeypatch, "stop", folder, "Stop", **extra) == 0
    with open_session(load_config(folder)) as s:
        assert s.ledger.status().window_tokens == 300


def test_parallel_sessions_lose_nothing(tmp_path: Path) -> None:
    """Sechs echte Hook-Prozesse in sechs Projekten gleichzeitig."""
    running = []
    for i in range(6):
        root = tmp_path / f"p{i}"
        root.mkdir()
        transcript = tmp_path / f"{i}.jsonl"
        transcript.write_text(_entry(f"m{i}", 100), encoding="utf-8")
        process = subprocess.Popen(
            [sys.executable, "-m", "heimdall", "hook", "user-prompt-submit"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=root,
        )
        payload = {"session_id": f"s{i}", "cwd": str(root), "transcript_path": str(transcript)}
        running.append((process, json.dumps(payload)))
    for process, text in running:
        assert process.stdin is not None
        process.stdin.write(text)
        process.stdin.close()
        process.stdin = None
    for process, _ in running:
        _, err = process.communicate(timeout=60)
        assert (process.returncode, err) == (0, "")
    with open_session(load_config(tmp_path / "p0")) as s:
        assert s.ledger.status().window_tokens == 600


def test_failed_ingest_rolls_back(folder: Path, tmp_path: Path) -> None:
    from heimdall.transcript import ingest

    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_entry("m", 300), encoding="utf-8")
    with open_session(load_config(folder)) as s:
        con = s.ledger.con
        with pytest.raises(duckdb.Error):  # Projektname als Liste passt nicht in die Spalte
            ingest(con, s.ledger, "s", transcript, project=object())  # type: ignore[arg-type]
        assert s.ledger.status().window_tokens == 0
        ingest(con, s.ledger, "s", transcript)
        assert s.ledger.status().window_tokens == 300


def test_init_config_global(
    folder: Path, heimdall_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    result = init_config(folder, auto_model=True, fetch=tags("qwen2.5:3b"), global_=True)
    assert result.path == heimdall_home / "config.toml"
    text = result.path.read_text(encoding="utf-8")
    assert "globale Konfiguration" in text and "db_path" not in text and "state_file" not in text
    assert load_config(folder).ollama.model == "qwen2.5:3b" and _files(folder) == set()
    assert main(["--root", str(folder), "init-config", "--global"]) == 1
    assert "existiert bereits" in capsys.readouterr().err
