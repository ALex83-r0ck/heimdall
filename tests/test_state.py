from datetime import timedelta
from pathlib import Path

from heimdall.state import BudgetLedger, StateStore, estimate_tokens
from tests.conftest import FakeClock


def test_render_preserves_manual_content(state: StateStore, tmp_path: Path) -> None:
    f = tmp_path / "STATE.md"
    f.write_text("# STATE\n\nManuell.\n", encoding="utf-8")
    state.set_phase("Phase 1")
    state.add_step("Gate gebaut")
    state.render()
    state.add_blocker("x")
    text = state.render().read_text(encoding="utf-8")
    assert text.startswith("# STATE\n\nManuell.\n")
    assert text.count("<!-- heimdall:begin -->") == 1
    assert "**Phase:** Phase 1" in text and "Gate gebaut" in text and "– x" in text


def test_resolve_blocker(state: StateStore) -> None:
    bid = state.add_blocker("y")
    assert state.resolve_blocker(bid)
    assert not state.resolve_blocker(bid)
    assert state.snapshot().blockers == []


def test_budget_window_and_pace(state: StateStore, clock: FakeClock) -> None:
    ledger: BudgetLedger = state._ledger
    ledger.add(500)
    clock.now += timedelta(hours=2)
    ledger.add(250)
    s = ledger.status()
    assert (s.window_tokens, s.hour_tokens, s.hourly_pace, s.over_pace) == (750, 250, 200, True)
    clock.now += timedelta(hours=4)
    assert ledger.status().window_tokens == 250


def test_estimate_tokens() -> None:
    assert estimate_tokens("abcdefgh") == 2
