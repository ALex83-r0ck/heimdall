import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import duckdb
import pytest

from heimdall.cli import main
from heimdall.config import BudgetConfig
from heimdall.state import BudgetLedger, parse_amount, week_bounds
from tests.conftest import FakeClock

# FakeClock startet Montag, 2026-12-14 12:00 UTC.


def _ledger(con: duckdb.DuckDBPyConnection, clock: FakeClock, **kw: object) -> BudgetLedger:
    settings = {"limit_5h": 1000, "weekly_token_limit": 10_000, "pace_factor": 100, **kw}
    return BudgetLedger(con, clock=clock, settings=BudgetConfig.model_validate(settings), tz=UTC)


def test_week_bounds_before_and_after_reset_hour() -> None:
    now = datetime(2026, 12, 14, 12)
    assert week_bounds(now, 0, 9, UTC) == (datetime(2026, 12, 14, 9), datetime(2026, 12, 21, 9))
    assert week_bounds(now, 0, 13, UTC) == (datetime(2026, 12, 7, 13), datetime(2026, 12, 14, 13))
    assert week_bounds(now, 6, 0, UTC)[0] == datetime(2026, 12, 13)


def test_week_bounds_respect_dst_change() -> None:
    try:
        berlin = ZoneInfo("Europe/Berlin")  # Zeitumstellung am 25.10.2026
    except ZoneInfoNotFoundError:
        pytest.skip("keine Zeitzonendaten (Windows ohne tzdata)")
    start, end = week_bounds(datetime(2026, 10, 22, 12), 0, 0, berlin)
    assert (start, end) == (datetime(2026, 10, 18, 22), datetime(2026, 10, 25, 23))


def test_windows_are_separate_and_stricter_one_wins(
    con: duckdb.DuckDBPyConnection, clock: FakeClock
) -> None:
    ledger = _ledger(con, clock)
    clock.now += timedelta(days=2)
    ledger.add(9500, ts=clock.now - timedelta(hours=20))  # nur Woche
    ledger.add(100)
    s = ledger.status()
    assert s.weekly is not None
    assert (s.window_tokens, s.weekly.tokens) == (100, 9600)
    assert (s.level, s.weekly.level, s.effective_status) == ("green", "red", "red")
    assert s.max_parallel_agents == 0
    assert json.loads(s.model_dump_json())["effective_status"] == "red"

    clock.now += timedelta(days=5)  # nach dem Wochen-Reset
    s = ledger.status()
    assert s.weekly is not None and s.weekly.tokens == 0 and s.effective_status == "green"


@pytest.mark.parametrize(("used", "level"), [(7499, "green"), (7500, "yellow"), (9000, "red")])
def test_weekly_thresholds(
    con: duckdb.DuckDBPyConnection, clock: FakeClock, used: int, level: str
) -> None:
    ledger = _ledger(con, clock)
    ledger.calibrate("weekly", used)
    assert ledger.status().effective_status == level


def test_calibration_sets_total_and_new_usage_adds_up(
    con: duckdb.DuckDBPyConnection, clock: FakeClock
) -> None:
    ledger = _ledger(con, clock)
    ledger.add(100, ts=clock.now - timedelta(hours=1))
    ledger.calibrate("5h", 400)
    assert (ledger.status().window_tokens, ledger.status().offset) == (400, 300)
    # Vor der Kalibrierung entstanden, erst danach gebucht: steckt schon in den 400.
    ledger.add(50, ts=clock.now - timedelta(minutes=5))
    assert ledger.status().window_tokens == 400
    clock.now += timedelta(minutes=10)
    ledger.add(20)
    assert ledger.status().window_tokens == 420
    clock.now += timedelta(hours=5)  # Kalibrierung verfällt mit dem 5h-Fenster
    s = ledger.status()
    assert (s.window_tokens, s.offset) == (0, 0)


def test_calibration_downwards_never_negative(
    con: duckdb.DuckDBPyConnection, clock: FakeClock
) -> None:
    ledger = _ledger(con, clock)
    ledger.add(600, ts=clock.now - timedelta(hours=4))
    ledger.add(200, ts=clock.now - timedelta(hours=1))
    ledger.calibrate("5h", 400)
    assert ledger.status().window_tokens == 400
    clock.now += timedelta(hours=2)  # 600er-Block fällt raus, Rest anteilig halbiert
    assert ledger.status().window_tokens == 100


def test_recalibration_is_not_cumulative(con: duckdb.DuckDBPyConnection, clock: FakeClock) -> None:
    ledger = _ledger(con, clock)
    for _ in range(2):
        ledger.calibrate("5h", 300)
        clock.now += timedelta(minutes=1)
    assert ledger.status().window_tokens == 300


def test_parse_amount() -> None:
    assert [parse_amount(x, 2000) for x in ("1500", "1_500", "120k", "1,2M", "45%")] == [
        1500,
        1500,
        120_000,
        1_200_000,
        900,
    ]
    with pytest.raises(ValueError, match="Limit"):
        parse_amount("45%", None)
    for bad in ("-5", "abc", "", "10x"):
        with pytest.raises(ValueError, match="ungültige Menge"):
            parse_amount(bad, 1)


def test_cli_budget_set(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / ".heimdall").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        "[tool.heimdall.budget]\nlimit_5h = 1000\nweekly_token_limit = 10000\n"
    )
    root = ["--root", str(tmp_path), "--json", "budget"]
    assert main([*root, "set", "--5h-used", "20%", "--weekly-used", "8000"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert (data["window_tokens"], data["weekly"]["tokens"]) == (200, 8000)
    assert (data["effective_status"], data["max_parallel_agents"]) == ("yellow", 1)
    assert "Woche: GELB" in (tmp_path / "STATE.md").read_text(encoding="utf-8")

    assert main([*root, "set"]) == 1
    assert main([*root, "set", "--5h-used", "900", "--weekly-used", "quatsch"]) == 1
    capsys.readouterr()
    assert main(root) == 0  # ungültiger zweiter Wert → nichts geschrieben
    assert json.loads(capsys.readouterr().out)["window_tokens"] == 200
    assert main([*root, "set", "--clear"]) == 0
    assert json.loads(capsys.readouterr().out)["weekly"]["tokens"] == 0
