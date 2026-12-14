import json
from collections.abc import Iterator
from typing import Any

import duckdb

from heimdall.hooks import (
    HookInput,
    HookOutput,
    post_tool_use,
    stop,
    to_loop_event,
)
from heimdall.loopguard import LoopGuard
from heimdall.models import CheckResult, GateResult, GateVerdict
from heimdall.smart import Compressor
from heimdall.state import StateStore
from heimdall.trim import error_signature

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
    out = _out(post_tool_use(inp, LoopGuard(con, 2), DET))
    updated = out["hookSpecificOutput"]["updatedToolOutput"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert len(updated["stdout"].splitlines()) <= 50
    assert "RuntimeError: kaputt" in updated["stdout"]
    assert updated["interrupted"] is False and updated["isImage"] is False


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


# --- Phase 4 -----------------------------------------------------------------


def test_ollama_then_fallback_failure_blocks(con: duckdb.DuckDBPyConnection) -> None:
    from heimdall.config import OllamaConfig, TrimConfig
    from heimdall.smart import OllamaSummarizer

    replies: Iterator[dict[str, Any] | Exception] = iter(
        [
            {
                "response": json.dumps(
                    {"root_cause": "div by zero", "normalized_signature": "ZeroDivisionError: x"}
                )
            },
            TimeoutError("timed out"),
        ]
    )

    def transport(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    cfg = OllamaConfig()
    compress = Compressor(TrimConfig(), cfg, OllamaSummarizer(cfg, transport))
    tb = "\n".join(
        ["Exit code 1", *[f"  frame {i}" for i in range(80)], "E   ZeroDivisionError: x"]
    )
    inp = HookInput(
        hook_event_name="PostToolUseFailure",
        session_id="s",
        tool_name="Bash",
        tool_input={"command": "pytest"},
        error=tb,
    )
    guard = LoopGuard(con, 2)
    post_tool_use(inp, guard, compress)
    out = _out(post_tool_use(inp, guard, compress))
    assert [r.source for r in compress.results] == ["ollama", "fallback"]
    assert out["continue"] is False


def _agent_response(text: str) -> dict[str, Any]:
    return {"status": "completed", "content": [{"type": "text", "text": text}], "totalTokens": 9}


def test_long_agent_report_is_compacted(con: duckdb.DuckDBPyConnection) -> None:
    text = "STATUS: done\nFILES: a.py\nDELTA:\n" + "\n".join(f"- {'y' * 500}" for _ in range(6))
    inp = HookInput(
        hook_event_name="PostToolUse", tool_name="Agent", tool_response=_agent_response(text)
    )
    out = _out(post_tool_use(inp, LoopGuard(con, 2), DET))
    updated = out["hookSpecificOutput"]["updatedToolOutput"]
    assert updated["status"] == "completed" and updated["totalTokens"] == 9
    assert len(updated["content"][0]["text"]) <= 1200
    assert "Vertrag eingehalten" in out["systemMessage"]


def test_short_or_unknown_agent_output_untouched(con: duckdb.DuckDBPyConnection) -> None:
    guard = LoopGuard(con, 2)
    short = HookInput(
        hook_event_name="PostToolUse", tool_name="Agent", tool_response=_agent_response("ok")
    )
    odd = HookInput(
        hook_event_name="PostToolUse", tool_name="Task", tool_response={"result": "x" * 5000}
    )
    assert post_tool_use(short, guard, DET) == HookOutput()
    assert post_tool_use(odd, guard, DET) == HookOutput()


def test_user_prompt_submit_warns_on_rollover_and_budget() -> None:
    from heimdall.hooks import user_prompt_submit
    from heimdall.models import BudgetStatus, ContextStatus

    ctx = ContextStatus(
        session="s",
        context_tokens=80_000,
        idle_s=900,
        cache_cold=True,
        rollover=True,
        reason="Kontext ~80k > 60k und Cache kalt",
    )
    budget = BudgetStatus(
        window_hours=5,
        window_tokens=800,
        hour_tokens=10,
        budget=1000,
        hourly_pace=200,
        over_pace=False,
        level="yellow",
        used_pct=0.8,
        max_parallel_agents=1,
    )
    out = _out(user_prompt_submit(ctx, budget))
    assert "heimdall rollover" in out["systemMessage"] and "GELB" in out["systemMessage"]
    extra = out["hookSpecificOutput"]
    assert extra["hookEventName"] == "UserPromptSubmit"
    assert "max_parallel_agents=1" in extra["additionalContext"]

    green = budget.model_copy(update={"level": "green", "max_parallel_agents": 3})
    assert user_prompt_submit(None, green) == HookOutput()
