from pathlib import Path

import pytest

from heimdall.cli import main


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text("[tool.heimdall]\nloop_threshold = 2\n")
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
    assert "window_5h=1200" in capsys.readouterr().out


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
    assert (root / ".heimdall").is_dir()
