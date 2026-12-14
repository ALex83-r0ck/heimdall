import json
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb

from heimdall.config import CacheConfig
from heimdall.models import SessionContext
from heimdall.rollover import evaluate
from heimdall.state import BudgetLedger
from heimdall.transcript import ingest, latest_context
from tests.conftest import FakeClock


def _assistant(mid: str, ts: str, usage: dict[str, int], sidechain: bool = False) -> dict[str, Any]:
    return {
        "type": "assistant",
        "timestamp": ts,
        "isSidechain": sidechain,
        "message": {"id": mid, "usage": usage},
    }


def _write(path: Path, entries: list[dict[str, Any]], partial: str = "") -> None:
    with path.open("a", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")
        fh.write(partial)


USAGE = {
    "input_tokens": 10,
    "output_tokens": 200,
    "cache_read_input_tokens": 40000,
    "cache_creation_input_tokens": 1000,
}


def test_ingest_books_usage_once_and_tracks_context(
    con: duckdb.DuckDBPyConnection, clock: FakeClock, tmp_path: Path
) -> None:
    ledger = BudgetLedger(con, clock=clock)
    path = tmp_path / "t.jsonl"
    ts = "2026-12-14T11:30:00.000Z"
    _write(
        path,
        [
            {"type": "user", "timestamp": ts, "message": {"content": "hi"}},
            _assistant("m1", ts, USAGE),
            _assistant("m1", ts, USAGE),  # gleicher Turn, zweiter Content-Block
            _assistant("s1", ts, {"input_tokens": 500}, sidechain=True),
        ],
        partial='{"type": "assistant", "message": {"id": "m2"',  # unvollständige Zeile
    )
    ctx = ingest(con, ledger, "sess", path, clock)
    assert ctx.booked_messages == 2
    assert ctx.context_tokens == 41210  # Sub-Agent zählt nicht zum Session-Kontext
    assert ctx.last_assistant_ts == datetime(2026, 12, 14, 11, 30)
    # Gewichtet: 10 + 200 + 40000*0.1 + 1000*1.25 + 500 (Sub-Agent) = 5960
    assert ledger.status().window_tokens == 5960

    again = ingest(con, ledger, "sess", path, clock)  # nichts Neues
    assert again.booked_messages == 0 and ledger.status().window_tokens == 5960

    with path.open("a", encoding="utf-8") as fh:  # Zeile vervollständigen
        fh.write(', "usage": {"input_tokens": 7}}, "timestamp": "2026-12-14T11:40:00Z"}\n')
    third = ingest(con, ledger, "sess", path, clock)
    assert third.booked_messages == 1 and third.context_tokens == 7
    assert latest_context(con) is not None


def test_garbage_lines_are_ignored(
    con: duckdb.DuckDBPyConnection, clock: FakeClock, tmp_path: Path
) -> None:
    path = tmp_path / "t.jsonl"
    path.write_text("kein json\n[1,2]\n" + json.dumps(_assistant("x", "nope", {})) + "\n")
    ctx = ingest(con, BudgetLedger(con, clock=clock), "s", path, clock)
    assert ctx.context_tokens == 0


def _ctx(tokens: int, idle_s: int | None) -> SessionContext:
    now = datetime(2026, 12, 14, 12, 0)
    from datetime import timedelta

    last = now - timedelta(seconds=idle_s) if idle_s is not None else None
    return SessionContext(session="s", context_tokens=tokens, last_assistant_ts=last)


NOW = datetime(2026, 12, 14, 12, 0)


def test_rollover_when_large_and_cache_cold() -> None:
    status = evaluate(_ctx(70_000, 600), NOW, CacheConfig())
    assert status.rollover and status.cache_cold and "Cache kalt" in status.reason


def test_no_rollover_when_large_but_cache_warm() -> None:
    assert not evaluate(_ctx(70_000, 60), NOW, CacheConfig()).rollover


def test_rollover_above_hard_limit_even_if_warm() -> None:
    assert evaluate(_ctx(130_000, 10), NOW, CacheConfig()).rollover


def test_small_context_never_rolls_over() -> None:
    assert not evaluate(_ctx(10_000, 9999), NOW, CacheConfig()).rollover
