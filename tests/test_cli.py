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
