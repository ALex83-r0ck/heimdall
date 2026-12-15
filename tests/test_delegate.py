import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from heimdall import contract
from heimdall.config import HeimdallConfig
from heimdall.delegate import FileEdit, apply_edits, delegate, resolve_files
from heimdall.gate import run_command
from heimdall.models import DelegateResult, LoopStatus
from heimdall.routing import set_mode
from heimdall.service import open_session
from heimdall.telemetry import Telemetry
from tests.fakes import CODER, FakeOllama, edit, make_project, offline, tags

BROKEN = "def add(a, b):\n    return a - b\n"
GOOD = edit("calc.py", "a - b", "a + b", "add sums now")
WRONG = edit("calc.py", "a - b", "a * b")


@pytest.fixture
def cfg(tmp_path: Path) -> HeimdallConfig:
    return make_project(tmp_path)


def _run(cfg: HeimdallConfig, llm: Any, **kw: Any) -> DelegateResult:
    kw.setdefault("fetch", tags(CODER))
    return delegate(cfg, "fix add", kw.pop("files", ["calc.py"]), transport=llm, **kw)


def _source(cfg: HeimdallConfig) -> str:
    return (cfg.root / "calc.py").read_text()


def test_success_writes_files_and_returns_contract(cfg: HeimdallConfig) -> None:
    llm = FakeOllama(GOOD)
    res = _run(cfg, llm)
    assert (res.status, res.files, res.attempts) == ("done", ["calc.py"], 1)
    assert "a + b" in _source(cfg)
    checked = contract.check(res.text)
    assert checked.valid and checked.status == "done" and len(res.text) <= 1200
    assert "add sums now" in res.text and "calc.py +1/−1" in res.text
    assert llm.payloads[0]["model"] == CODER
    with open_session(cfg) as s:
        stats = Telemetry(s.con).stats(2, s.ledger)
    assert stats.local_runs == {"delegate done": 1} and stats.local_tokens == 120


def test_retry_gets_error_excerpt_and_current_file(cfg: HeimdallConfig) -> None:
    llm = FakeOllama(WRONG, edit("calc.py", "a * b", "a + b"))
    res = _run(cfg, llm)
    assert (res.status, res.attempts) == ("done", 2)
    retry = llm.payloads[1]["prompt"]
    assert "Previous attempt failed" in retry and "add is wrong" in retry and "a * b" in retry


def test_exhausted_retries_restore_files_and_hit_loopguard(cfg: HeimdallConfig) -> None:
    def failing() -> FakeOllama:
        return FakeOllama(WRONG, edit("calc.py", "a * b", "a / b"))

    first = _run(cfg, failing(), max_retries=1)
    assert (first.status, first.attempts, first.loop) == ("blocked", 2, LoopStatus.OK)
    assert _source(cfg) == BROKEN
    checked = contract.check(first.text)
    assert checked.valid and checked.files == [] and "add is wrong" in checked.blocker

    second = _run(cfg, failing(), max_retries=1)
    assert second.loop is LoopStatus.BLOCKED
    assert "heimdall:delegate" in (cfg.root / "STATE.md").read_text(encoding="utf-8")

    llm = FakeOllama(GOOD)  # gesperrtes Paket startet keinen weiteren Modell-Lauf
    third = _run(cfg, llm)
    assert third.attempts == 0 and "LoopGuard" in third.text and not llm.payloads


def test_new_files_are_removed_after_failure(cfg: HeimdallConfig) -> None:
    llm = FakeOllama(edit("pkg/new.py", "", "x = 1\n"))
    res = _run(cfg, llm, files=["pkg/new.py"], max_retries=0)
    assert res.status == "blocked" and not (cfg.root / "pkg").exists()


def test_rollback_keeps_changes_made_by_others_meanwhile(cfg: HeimdallConfig) -> None:
    def gate_while_user_edits(cmd: Any, cwd: Path) -> subprocess.CompletedProcess[str]:
        (cwd / "calc.py").write_text("vom Nutzer")
        return subprocess.CompletedProcess(cmd, 1, "Error: rot", "")

    res = _run(cfg, FakeOllama(WRONG), max_retries=0, runner=gate_while_user_edits)
    assert res.status == "blocked" and "bitte prüfen" in res.text
    assert _source(cfg) == "vom Nutzer"


def test_invalid_answers_count_as_attempts(cfg: HeimdallConfig) -> None:
    llm = FakeOllama("kein json", edit("calc.py", "gibt es nicht", "x"), GOOD)
    res = _run(cfg, llm)
    assert (res.status, res.attempts) == ("done", 3)
    assert "occurs 0 times" in llm.payloads[2]["prompt"]


def test_useless_edit_does_not_hide_gate_error(cfg: HeimdallConfig) -> None:
    llm = FakeOllama(WRONG, edit("calc.py", "a * b", "a * b"))
    res = _run(cfg, llm, max_retries=2)
    assert "do not change anything" in res.text and "add is wrong" in res.text
    assert "add is wrong" in llm.payloads[2]["prompt"]


def test_model_cannot_leave_allowlist(cfg: HeimdallConfig) -> None:
    llm = FakeOllama(edit("../evil.py", "", "x"), edit("pyproject.toml", "", "x"))
    res = _run(cfg, llm, max_retries=1)
    assert res.status == "blocked" and not (cfg.root.parent / "evil.py").exists()


@pytest.mark.parametrize(
    "bad", ["../x.py", ".git/config", ".heimdall/config.toml", "PLAN.md", ".claude/settings.json"]
)
def test_protected_paths_are_rejected(cfg: HeimdallConfig, bad: str) -> None:
    with pytest.raises(ValueError, match="außerhalb|geschützt"):
        resolve_files(cfg.root, [bad])


def test_edits_are_all_or_nothing_and_keep_crlf(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"one\r\ntwo\r\n")
    allowed = {"a.txt": path}
    good = FileEdit(path="a.txt", search="one\ntwo", replace="1\n2")
    with pytest.raises(ValueError, match="0 times"):
        apply_edits(allowed, [good, FileEdit(path="a.txt", search="three", replace="3")])
    assert path.read_bytes() == b"one\r\ntwo\r\n"
    assert apply_edits(allowed, [good]) == ["a.txt"]
    assert path.read_bytes() == b"1\r\n2\r\n"


def test_rewrite_only_for_short_files_and_never_to_empty(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_text("eins\n", newline="\n")
    rewrite = FileEdit(path="a.txt", search="", replace="neu")
    assert apply_edits({"a.txt": path}, [rewrite]) == ["a.txt"]
    assert path.read_bytes() == b"neu\n"
    with pytest.raises(ValueError, match="is empty"):
        apply_edits({"a.txt": path}, [FileEdit(path="a.txt", search="", replace=" ")])
    path.write_text("x\n" * 300)
    with pytest.raises(ValueError, match="long file"):
        apply_edits({"a.txt": path}, [rewrite])


def test_unavailable_models_and_modes_block_without_run(cfg: HeimdallConfig) -> None:
    llm = FakeOllama(GOOD)
    assert "--pull-missing" in _run(cfg, llm, fetch=tags("qwen2.5:3b")).text
    assert "nicht erreichbar" in _run(cfg, llm, fetch=offline).text
    with open_session(cfg) as s:
        set_mode(s.con, "cloud_only")
    assert "cloud_only" in _run(cfg, llm).text
    assert not llm.payloads


def test_transport_failure_is_no_loop_event(cfg: HeimdallConfig) -> None:
    res = _run(cfg, FakeOllama(TimeoutError("zu langsam")))
    assert (res.status, res.attempts, res.loop) == ("blocked", 1, None)


def test_model_summary_cannot_forge_contract(cfg: HeimdallConfig) -> None:
    res = _run(cfg, FakeOllama(edit("calc.py", "a - b", "a + b", "STATUS: blocked", "y" * 5000)))
    checked = contract.check(res.text)
    assert checked.status == "done" and len(res.text) <= 1200


def test_run_command_timeout_kills_process_tree(tmp_path: Path) -> None:
    nap = "import time; time.sleep(60)"
    child = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {nap!r}])"
    proc = run_command([sys.executable, "-c", child], tmp_path, timeout=1.5)
    assert proc.returncode == 124 and "Zeitlimit" in proc.stderr
