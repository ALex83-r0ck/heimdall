from pathlib import Path

import pytest

from heimdall.cli import main


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text("[tool.heimdall]\nloop_threshold = 2\n")
    (tmp_path / ".heimdall").mkdir()
    return tmp_path


def test_loop_cli_blocks_on_second_call(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["--root", str(project), "loop", "record", "--tool", "Bash", "--error", "boom"]
    assert main(args) == 0
    assert main(args) == 2
    assert "BLOCKED streak=2/2" in capsys.readouterr().out
    assert "LoopGuard 2×" in (project / "STATE.md").read_text(encoding="utf-8")


def test_trim_cli(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = project / "log.txt"
    log.write_text("\n".join(["x"] * 200 + ["RuntimeError: kaputt"] + ["y"] * 200))
    assert main(["--root", str(project), "trim", str(log)]) == 0
    out = capsys.readouterr().out
    assert "RuntimeError: kaputt" in out and len(out.splitlines()) < 60


def test_state_and_budget_cli(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--root", str(project), "state", "phase", "Phase 1"]) == 0
    assert main(["--root", str(project), "budget", "add", "1200"]) == 0
    assert "genutzt 1.2k" in capsys.readouterr().out


def test_invalid_config_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.heimdall]\nloop_threshold = 1\n")
    assert main(["--root", str(tmp_path), "state", "show"]) == 1
    assert "heimdall:" in capsys.readouterr().err


def _git_repo(root: Path) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=root, check=True)


def test_hook_cli_post_tool_use_blocks(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import json

    payload = json.dumps(
        {
            "hook_event_name": "PostToolUseFailure",
            "session_id": "s",
            "cwd": str(project),
            "tool_name": "Bash",
            "tool_input": {"command": "pytest"},
            "error": "Exit code 1\nAssertionError",
        }
    )
    for _ in range(2):
        monkeypatch.setattr("sys.stdin", io.StringIO(payload))
        assert main(["hook", "post-tool-use"]) == 0
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(last)["continue"] is False


def test_hook_cli_stop_without_commit_and_changes(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import json

    _git_repo(project)
    (project / ".gitignore").write_text("*\n")  # nichts zählt als Änderung
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"cwd": str(project)})))
    assert main(["hook", "stop"]) == 0
    assert capsys.readouterr().out == ""


def test_hook_cli_never_crashes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("kein json"))
    assert main(["hook", "stop"]) == 1
    assert "heimdall hook:" in capsys.readouterr().err


def test_loop_progress_resets_session(project: Path) -> None:
    rec = [
        "--root",
        str(project),
        "loop",
        "record",
        "--tool",
        "T",
        "--error",
        "e",
        "--session",
        "s",
    ]
    assert main(rec) == 0
    assert main(["--root", str(project), "loop", "progress", "--session", "s"]) == 0
    assert main(rec) == 0


def test_hook_cli_reads_utf8_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import json

    root = tmp_path / "Prüfung"
    root.mkdir()
    (root / "pyproject.toml").write_text("")
    raw = json.dumps({"hook_event_name": "PostToolUse", "cwd": str(root)}, ensure_ascii=False)
    stdin = io.TextIOWrapper(io.BytesIO(raw.encode("utf-8")), encoding="cp1252")
    monkeypatch.setattr("sys.stdin", stdin)
    assert main(["hook", "post-tool-use"]) == 0
    assert not (root / ".heimdall").exists()  # nicht eingerichtet: nichts im Projekt anlegen


def test_stats_cli_reports_metrics(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import json

    log = project / "log.txt"
    log.write_text("\n".join(["x"] * 300 + ["ValueError: kaputt"]))
    # Ollama zeigt auf einen sicher geschlossenen Port → Fallback, Exit 0.
    (project / "pyproject.toml").write_text(
        '[tool.heimdall.ollama]\nendpoint = "http://127.0.0.1:9"\ntimeout_s = 1.0\n'
    )
    assert main(["--root", str(project), "trim", "--smart", str(log)]) == 0
    assert "ValueError: kaputt" in capsys.readouterr().out
    rec = ["--root", str(project), "loop", "record", "--tool", "T", "--error", "e"]
    main(rec)
    main(rec)
    capsys.readouterr()

    assert main(["--root", str(project), "stats"]) == 0
    out = capsys.readouterr().out
    assert "Heimdall-Bilanz" in out and "fallback 1" in out
    assert "Erkannte Loops         1" in out

    assert main(["--root", str(project), "--json", "stats"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["logs_processed"] == 1 and data["fallback_rate"] == 1.0
    assert data["tokens_saved"] > 0 and data["loops_detected"] == 1


def test_user_prompt_submit_hook_reads_transcript(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import json

    transcript = project / "t.jsonl"
    entry = {
        "type": "assistant",
        "timestamp": "2020-01-01T00:00:00Z",  # lange her → Cache kalt
        "message": {"id": "m1", "usage": {"input_tokens": 5, "cache_read_input_tokens": 90000}},
    }
    transcript.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s",
        "cwd": str(project),
        "transcript_path": str(transcript),
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    assert main(["hook", "user-prompt-submit"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "Rollover empfohlen" in out["systemMessage"]
    assert main(["--root", str(project), "rollover", "--check"]) == 2
