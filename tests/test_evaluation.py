"""`heimdall report`: alle Projekte, nur im Zeitraum, mit festen Urteilsschwellen."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from heimdall.cli import main
from heimdall.db import connect
from heimdall.evaluation import build_report, format_report

NOW = datetime(2026, 12, 16, 12, 0)
RECENT, OLD = NOW - timedelta(days=1), NOW - timedelta(days=30)


def _budget(home: Path, sessions: int, tokens: int, ts: datetime = RECENT) -> None:
    con = connect(home / "heimdall.duckdb")
    for i in range(sessions):
        con.execute(
            "INSERT INTO booked_messages (message_id, session, input, output, cache_read,"
            " cache_write, booked) VALUES (?, ?, ?, 0, 1000, 0, ?)",
            [f"m{i}-{ts:%d}", f"s{i}", tokens, ts],
        )
        con.execute(
            "INSERT OR REPLACE INTO transcript_cursor (session, path, offset_bytes, updated,"
            " project) VALUES (?, 'x', 0, ?, 'demo-1234')",
            [f"s{i}", ts],
        )
    con.close()


def _project(
    db: Path,
    *,
    trims: int = 0,
    raw: int = 0,
    delegate: tuple[str, ...] = (),
    stop_red: int = 0,
    loops: int = 0,
    ts: datetime = RECENT,
) -> None:
    con = connect(db)
    for _ in range(trims):
        con.execute(
            "INSERT INTO trim_events (ts, origin, source, raw_chars, out_chars)"
            " VALUES (?, 'hook', 'deterministic', ?, 400)",
            [ts, raw],
        )
    for status in delegate:
        con.execute(
            "INSERT INTO local_runs (ts, kind, model, status, attempts, input_tokens,"
            " output_tokens, latency_ms) VALUES (?, 'delegate', 'm', ?, 1, 2000, 500, 90000)",
            [ts, status],
        )
    for _ in range(stop_red):
        con.execute(
            "INSERT INTO gate_events (ts, origin, verdict) VALUES (?, 'hook:stop', 'BUILD_FAILED')",
            [ts],
        )
    for _ in range(loops):
        con.execute(
            "INSERT INTO loop_events (ts, tool_name, target, error_signature, hash, streak)"
            " VALUES (?, 'Bash', '', 'e', 'h', 2)",
            [ts],
        )
    con.close()


def _verdicts(**kw: object) -> dict[str, str]:
    report = build_report(7, now=NOW, **kw)  # type: ignore[arg-type]
    return {f.feature: f.verdict for f in report.findings}


def test_empty_home_reports_nothing_used() -> None:
    report = build_report(7, now=NOW)
    assert report.usage.sessions == 0 and report.databases == []
    assert {f.verdict for f in report.findings} == {"nicht genutzt"}
    assert "vorläufig" in format_report(report)


def test_verdicts_follow_thresholds(heimdall_home: Path) -> None:
    _budget(heimdall_home, sessions=4, tokens=500_000)
    _project(
        heimdall_home / "projects" / "demo-1234" / "heimdall.duckdb",
        trims=6,
        raw=60_000,
        delegate=("done", "blocked", "blocked", "blocked"),
        stop_red=1,
        loops=2,
    )
    v = _verdicts()
    assert v["Log-Kürzung"] == "lohnt"  # 6 × ~14.9k = ~89k > 50k
    assert v["Lokale Delegation"] == "lohnt nicht"  # 1 von 4
    assert v["Phase-Gate"] == "lohnt" and v["LoopGuard"] == "unklar"
    report = build_report(7, now=NOW)
    assert report.usage.sessions == 4 and report.usage.by_project == {"demo-1234": 2_000_000}
    text = format_report(report)
    assert "LOHNT NICHT" in text and "demo-1234 2.00M" in text and "25%" in text


def test_small_savings_and_old_data_are_excluded(heimdall_home: Path) -> None:
    _budget(heimdall_home, sessions=4, tokens=5_000_000)
    _budget(heimdall_home, sessions=4, tokens=9_000_000, ts=OLD)  # außerhalb des Zeitraums
    db = heimdall_home / "projects" / "p" / "heimdall.duckdb"
    _project(db, trims=6, raw=2_000)
    _project(db, trims=50, raw=900_000, delegate=("done",) * 5, ts=OLD)
    assert build_report(7, now=NOW).usage.input == 20_000_000
    v = _verdicts()
    assert v["Log-Kürzung"] == "lohnt nicht" and v["Lokale Delegation"] == "nicht genutzt"


def test_known_managed_projects_are_included(tmp_path: Path, heimdall_home: Path) -> None:
    _budget(heimdall_home, sessions=1, tokens=100)
    root = tmp_path / "eingerichtet"
    (root / ".heimdall").mkdir(parents=True)
    _project(root / ".heimdall" / "heimdall.duckdb", delegate=("done",) * 3)
    assert _verdicts()["Lokale Delegation"] == "nicht genutzt"
    v = _verdicts(known_projects=[root, tmp_path / "fehlt"])
    assert v["Lokale Delegation"] == "lohnt" and v["Log-Kürzung"] == "nicht genutzt"


def test_report_cli_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--root", str(tmp_path), "--json", "report", "--days", "3"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["days"] == 3 and len(data["findings"]) == 6
    assert list(tmp_path.iterdir()) == []  # Auswertung legt im Ordner nichts an
    with pytest.raises(ValueError):
        build_report(0)
