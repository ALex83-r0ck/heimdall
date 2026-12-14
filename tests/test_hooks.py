import json
from typing import Any

import duckdb

from heimdall.hooks import (
    HookInput,
    HookOutput,
    error_signature,
    post_tool_use,
    stop,
    to_loop_event,
)
from heimdall.loopguard import LoopGuard
from heimdall.models import CheckResult, GateResult, GateVerdict
from heimdall.smart import Compressor
from heimdall.state import StateStore

DET = Compressor.deterministic()


def _out(o: HookOutput) -> dict[str, Any]:
    return json.loads(o.stdout) if o.stdout else {}


def _failure(err: str = "Exit code 1\nValueError: boom") -> HookInput:
    return HookInput(
        hook_event_name="PostToolUseFailure",
        session_id="s1",
        tool_name="Bash",
        tool_input={"command": "pytest"},
        error=err,
    )


def test_second_identical_failure_stops_claude(
    con: duckdb.DuckDBPyConnection, state: StateStore
) -> None:
    guard = LoopGuard(con, 2, state)
    assert post_tool_use(_failure(), guard, DET) == HookOutput()
    out = _out(post_tool_use(_failure(), guard, DET))
    assert out["continue"] is False
    assert "LoopGuard" in out["stopReason"] and "ValueError: boom" in out["stopReason"]
    assert len(state.snapshot().blockers) == 1


def test_identical_file_change_twice_blocks(con: duckdb.DuckDBPyConnection) -> None:
    guard = LoopGuard(con, 2)
    edit = HookInput(
        hook_event_name="PostToolUse",
        tool_name="Edit",
        tool_input={"file_path": "a.py", "old_string": "x", "new_string": "y"},
        tool_response={"filePath": "a.py"},
    )
    assert post_tool_use(edit, guard, DET) == HookOutput()
    assert _out(post_tool_use(edit, guard, DET))["continue"] is False


def test_successful_bash_is_not_a_loop_event() -> None:
    inp = HookInput(
        hook_event_name="PostToolUse",
        tool_name="Bash",
        tool_input={"command": "rg ValueError"},
        tool_response={"stdout": "x.py: ValueError", "stderr": ""},
    )
    assert to_loop_event(inp) is None


def test_long_bash_output_is_replaced_with_trimmed_version(
    con: duckdb.DuckDBPyConnection, state: StateStore
) -> None:
    log = "\n".join([f"line {i}" for i in range(500)] + ["RuntimeError: kaputt"])
    inp = HookInput(
        hook_event_name="PostToolUse",
        tool_name="Bash",
        tool_input={"command": "make"},
        tool_response={"stdout": log, "stderr": "", "interrupted": False, "isImage": False},
    )
    out = _out(post_tool_use(inp, LoopGuard(con, 2), DET, state._ledger))
    updated = out["hookSpecificOutput"]["updatedToolOutput"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert len(updated["stdout"].splitlines()) <= 50
    assert "RuntimeError: kaputt" in updated["stdout"]
    assert updated["interrupted"] is False and updated["isImage"] is False
    assert state._ledger.status().window_tokens > 0


def test_short_bash_output_untouched(con: duckdb.DuckDBPyConnection) -> None:
    inp = HookInput(
        hook_event_name="PostToolUse",
        tool_name="Bash",
        tool_response={"stdout": "ok", "stderr": ""},
    )
    assert post_tool_use(inp, LoopGuard(con, 2), DET) == HookOutput()


def test_error_signature_prefers_last_error_line() -> None:
    assert error_signature("Exit code 1\nTraceback (most recent call last):\nKeyError: 'a'") == (
        "KeyError: 'a'"
    )
    assert error_signature("Exit code 127\nnope") == "Exit code 127"


# --- Stop ------------------------------------------------------------------

RED = GateResult(
    verdict=GateVerdict.BUILD_FAILED,
    checks=[
        CheckResult(
            name="ruff", command=["ruff"], exit_code=1, ok=False, excerpt="a.py:1:1: F401 unused"
        )
    ],
)
STOP = HookInput(hook_event_name="Stop", session_id="s1")


def _gate(verdict: GateVerdict) -> GateResult:
    return GateResult(verdict=verdict, changed_lines=20, threshold=15)


def test_stop_red_build_blocks_then_escalates(con: duckdb.DuckDBPyConnection) -> None:
    guard = LoopGuard(con, 2)
    first = _out(stop(STOP, guard, lambda: 20, lambda: RED))
    assert first["decision"] == "block" and "F401" in first["reason"]
    second = _out(stop(STOP, guard, lambda: 20, lambda: RED))
    assert second["continue"] is False  # gleicher roter Stand → an Nutzer eskalieren


def test_stop_skip_review_passes_with_status(con: duckdb.DuckDBPyConnection) -> None:
    out = _out(stop(STOP, LoopGuard(con, 2), lambda: 3, lambda: _gate(GateVerdict.SKIP_REVIEW)))
    assert "decision" not in out and "SKIP_REVIEW" in out["systemMessage"]


def test_stop_review_ready_reports(con: duckdb.DuckDBPyConnection) -> None:
    out = _out(stop(STOP, LoopGuard(con, 2), lambda: 20, lambda: _gate(GateVerdict.REVIEW_READY)))
    assert "REVIEW_READY" in out["systemMessage"]


def test_stop_without_changes_skips_gate(con: duckdb.DuckDBPyConnection) -> None:
    def boom() -> GateResult:
        raise AssertionError("Gate darf nicht laufen")

    assert stop(STOP, LoopGuard(con, 2), lambda: 0, boom) == HookOutput()


def test_green_gate_resets_loop_streak(con: duckdb.DuckDBPyConnection) -> None:
    guard = LoopGuard(con, 2)
    stop(STOP, guard, lambda: 20, lambda: RED)
    stop(STOP, guard, lambda: 20, lambda: _gate(GateVerdict.SKIP_REVIEW))
    assert _out(stop(STOP, guard, lambda: 20, lambda: RED))["decision"] == "block"


def test_successful_string_response_is_not_a_loop_event() -> None:
    inp = HookInput(hook_event_name="PostToolUse", tool_name="mcp__x__y", tool_response="ok")
    assert to_loop_event(inp) is None


def test_stop_uses_ollama_signature_for_loopguard(con: duckdb.DuckDBPyConnection) -> None:
    def red(excerpt: str) -> GateResult:
        check = CheckResult(
            name="pytest",
            command=["pytest"],
            exit_code=1,
            ok=False,
            excerpt=excerpt,
            signature="AssertionError: totals differ",
        )
        return GateResult(verdict=GateVerdict.BUILD_FAILED, checks=[check])

    guard = LoopGuard(con, 2)
    assert _out(stop(STOP, guard, lambda: 20, lambda: red("run 1 at 0x1")))["decision"] == "block"
    assert _out(stop(STOP, guard, lambda: 20, lambda: red("run 2 other text")))["continue"] is False
