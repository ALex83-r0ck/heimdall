import duckdb

from heimdall.loopguard import LoopGuard, event_hash
from heimdall.models import LoopEvent, LoopStatus
from heimdall.state import StateStore

ERR = LoopEvent(tool_name="Edit", target="src/x.py", error_signature="ValueError: boom")


def test_second_identical_event_blocks_and_writes_state(
    con: duckdb.DuckDBPyConnection, state: StateStore
) -> None:
    guard = LoopGuard(con, threshold=2, state=state)
    assert guard.record(ERR).status is LoopStatus.OK
    verdict = guard.record(ERR)
    assert verdict.status is LoopStatus.BLOCKED
    assert verdict.streak == 2
    text = state.render().read_text(encoding="utf-8")
    assert "LoopGuard 2× ohne Fortschritt – Edit @ src/x.py: ValueError: boom" in text


def test_different_event_and_progress_reset_streak(
    con: duckdb.DuckDBPyConnection, state: StateStore
) -> None:
    guard = LoopGuard(con, threshold=2, state=state)
    guard.record(ERR)
    other = LoopEvent(tool_name="Edit", target="src/x.py", error_signature="KeyError")
    assert guard.record(other).status is LoopStatus.OK
    guard.progress()
    assert guard.record(other).status is LoopStatus.OK


def test_blocker_written_only_once_per_streak(
    con: duckdb.DuckDBPyConnection, state: StateStore
) -> None:
    guard = LoopGuard(con, threshold=2, state=state)
    for _ in range(4):
        guard.record(ERR)
    assert len(state.snapshot().blockers) == 1


def test_hash_ignores_memory_addresses_and_whitespace() -> None:
    a = LoopEvent(tool_name="Bash", error_signature="obj at 0x7f00aa  failed")
    b = LoopEvent(tool_name="Bash", error_signature="obj at 0x7f11bb failed ")
    assert event_hash(a) == event_hash(b)


def test_streaks_are_scoped_per_session(con: duckdb.DuckDBPyConnection) -> None:
    guard = LoopGuard(con, threshold=2)
    a = ERR.model_copy(update={"session": "a"})
    b = ERR.model_copy(update={"session": "b"})
    guard.record(a)
    guard.record(b)  # andere Session unterbricht Serie von "a" nicht
    assert guard.record(a).status is LoopStatus.BLOCKED
