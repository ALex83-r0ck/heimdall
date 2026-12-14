import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from heimdall.config import GateConfig, TrimConfig
from heimdall.gate import GateError, event_gate, phase_gate
from heimdall.models import GateVerdict


class FakeRunner:
    def __init__(
        self,
        ruff: int = 0,
        pytest_rc: int = 0,
        numstat: str = "",
        git_rc: int = 0,
        untracked: str = "",
    ):
        self.results = {
            "ls-files": (0, untracked),
            "rev-parse": (0, "abc123"),
            "ruff": (ruff, "src/a.py:1:1: F401 unused import\n" * 300),
            "pytest": (pytest_rc, "FAILED tests/test_a.py::t - AssertionError"),
            "git": (git_rc, numstat),
        }
        self.calls: list[list[str]] = []

    def __call__(self, cmd: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(cmd))
        key = cmd[1] if cmd[1] in self.results else "git" if cmd[0] == "git" else cmd[2]
        rc, out = self.results[key]
        return subprocess.CompletedProcess(list(cmd), rc, out, "fatal: bad" if rc else "")


def _gate(runner: FakeRunner) -> tuple[GateVerdict, int]:
    r = phase_gate(GateConfig(min_changed_lines=15), TrimConfig(), Path(), runner)
    return r.verdict, r.exit_code


def test_red_linter_aborts_without_review_or_diff() -> None:
    runner = FakeRunner(ruff=1, numstat="100\t0\tx.py")
    assert _gate(runner) == (GateVerdict.BUILD_FAILED, 1)
    assert [c[0] for c in runner.calls] == ["uv"]  # fail-fast, kein pytest, kein git


def test_red_tests_abort() -> None:
    assert _gate(FakeRunner(pytest_rc=1, numstat="100\t0\tx.py")) == (GateVerdict.BUILD_FAILED, 1)


def test_trivial_diff_skips_review() -> None:
    assert _gate(FakeRunner(numstat="3\t2\ta.py\n-\t-\timg.png")) == (GateVerdict.SKIP_REVIEW, 2)


def test_green_build_and_relevant_diff_ready() -> None:
    assert _gate(FakeRunner(numstat="10\t2\ta.py\n3\t0\tb.py")) == (GateVerdict.REVIEW_READY, 0)


def test_failure_excerpt_is_trimmed() -> None:
    r = phase_gate(GateConfig(), TrimConfig(), Path(), FakeRunner(ruff=1))
    assert len(r.checks[0].excerpt.splitlines()) <= TrimConfig().max_lines


def test_git_failure_raises() -> None:
    with pytest.raises(GateError):
        phase_gate(GateConfig(), TrimConfig(), Path(), FakeRunner(git_rc=128))


def test_untracked_files_count_towards_diff(tmp_path: Path) -> None:
    (tmp_path / "new.py").write_text("x = 1\n" * 20)
    (tmp_path / "img.bin").write_bytes(b"\0\1\2")
    runner = FakeRunner(untracked="new.py\0img.bin\0")
    r = phase_gate(GateConfig(min_changed_lines=15), TrimConfig(), tmp_path, runner)
    assert (r.verdict, r.changed_lines) == (GateVerdict.REVIEW_READY, 20)


@pytest.mark.skipif(shutil.which("git") is None, reason="git fehlt")
def test_repo_without_commit_counts_staged_and_untracked(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "staged.py").write_text("a = 1\n" * 10)
    (tmp_path / "new.py").write_text("b = 2\n" * 7)
    git("add", "staged.py")
    r = event_gate(GateConfig(min_changed_lines=15), tmp_path)
    assert (r.verdict, r.changed_lines) == (GateVerdict.DIFF_RELEVANT, 17)
