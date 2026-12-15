from datetime import timedelta
from pathlib import Path

import duckdb
import pytest

from heimdall.cli import main
from heimdall.config import BudgetConfig, load_config
from heimdall.state import BudgetLedger
from tests.conftest import FakeClock


def _ledger(con: duckdb.DuckDBPyConnection, clock: FakeClock, **kw: object) -> BudgetLedger:
    return BudgetLedger(
        con, clock=clock, settings=BudgetConfig.model_validate({"limit_5h": 1000, **kw})
    )


def test_cache_weights_apply(con: duckdb.DuckDBPyConnection, clock: FakeClock) -> None:
    ledger = _ledger(con, clock)
    ledger.add(1000, kind="cache_read")  # ×0.1
    ledger.add(100, kind="cache_write")  # ×1.25
    ledger.add(50, kind="output")
    assert ledger.status().window_tokens == 100 + 125 + 50


def test_slices_and_window(con: duckdb.DuckDBPyConnection, clock: FakeClock) -> None:
    ledger = _ledger(con, clock)
    now = clock.now
    for hours_ago, tokens in [(4.5, 10), (2.5, 20), (0.5, 30), (6, 999)]:
        ledger.add(tokens, ts=now - timedelta(hours=hours_ago))
    s = ledger.status()
    assert s.slices == [10, 0, 20, 0, 30]  # älteste zuerst, >5h fällt raus
    assert (s.window_tokens, s.hour_tokens) == (60, 30)


@pytest.mark.parametrize(
    ("used", "level", "agents"),
    [(100, "green", 3), (760, "yellow", 1), (950, "red", 0)],
)
def test_levels_and_concurrency(
    con: duckdb.DuckDBPyConnection, clock: FakeClock, used: int, level: str, agents: int
) -> None:
    ledger = _ledger(con, clock, pace_factor=100)  # Pace hier ausklammern
    ledger.add(used, ts=clock.now - timedelta(hours=3))
    s = ledger.status()
    assert (s.level, s.max_parallel_agents) == (level, agents)
    assert s.remaining == 1000 - used


def test_hourly_pace_exceeded_lowers_agents(
    con: duckdb.DuckDBPyConnection, clock: FakeClock
) -> None:
    ledger = _ledger(con, clock)
    ledger.add(250)  # Pace = 1000/5 = 200/h
    s = ledger.status()
    assert s.over_pace and s.level == "yellow" and s.max_parallel_agents == 1
    assert s.hours_to_exhaustion == 3.0  # 750 verbleibend / 250 pro h


def test_no_limit_stays_green(con: duckdb.DuckDBPyConnection, clock: FakeClock) -> None:
    s = BudgetLedger(con, clock=clock).status()
    assert s.level == "green" and s.remaining is None and s.max_parallel_agents == 3


def test_invalid_budget_config_rejected() -> None:
    with pytest.raises(ValueError):
        BudgetConfig(warn_pct=0.9, critical_pct=0.8)
    with pytest.raises(ValueError):
        BudgetConfig(weights={"bogus": 1.0})


def test_config_sections_from_toml(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.heimdall.budget]\nlimit_5h = 500000\nwarn_pct = 0.7\n"
        "[tool.heimdall.cache]\nttl_s = 600\ncontext_soft_tokens = 50000\n"
    )
    cfg = load_config(tmp_path)
    assert (cfg.budget_limit, cfg.budget.warn_pct) == (500000, 0.7)
    assert (cfg.cache.ttl_s, cfg.cache.context_soft_tokens) == (600, 50000)


def test_budget_cli_json_and_state(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / ".heimdall").mkdir()
    import json

    (tmp_path / "pyproject.toml").write_text("[tool.heimdall.budget]\nlimit_5h = 1000\n")
    root = ["--root", str(tmp_path)]
    assert main([*root, "budget", "add", "900", "--kind", "output"]) == 0
    capsys.readouterr()
    assert main([*root, "--json", "budget"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["level"] == "red" and data["max_parallel_agents"] == 0
    state = (tmp_path / "STATE.md").read_text(encoding="utf-8")
    assert "Ampel: ROT" in state and "max_parallel_agents=0 (pausieren)" in state
