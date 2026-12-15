"""Projektübergreifendes Budget in `~/.heimdall/heimdall.duckdb`.

Die DB wird erst beim ersten Zugriff geöffnet und nur kurz gehalten: Parallele Sessions in
anderen Projekten teilen sich denselben Datei-Lock. Verbrauch, den ältere Versionen in der
Projekt-DB gebucht haben, wird beim Öffnen übernommen (nur neue Zeilen, nie doppelt).
"""

import uuid
from datetime import timedelta
from typing import Any

import duckdb

from heimdall.config import HeimdallConfig
from heimdall.db import connect, utc_now
from heimdall.state import BudgetLedger

RETRIES, DELAY_S = 40, 0.05  # höchstens ~2 s warten; ein Hook hält den Lock nur Millisekunden
KEEP = timedelta(days=8)
BOOKED = (
    "message_id, request_id, session, sidechain, input, output, cache_read, cache_write, booked"
)
CURSOR = "session, path, offset_bytes, last_message_id, last_assistant_ts, context_tokens, updated"


def open_ledger(cfg: HeimdallConfig, project: duckdb.DuckDBPyConnection) -> BudgetLedger:
    def opener() -> duckdb.DuckDBPyConnection:
        con = connect(cfg.budget_file, RETRIES, DELAY_S)
        try:
            adopt(con, project, cfg.slug)
        except BaseException:
            con.close()
            raise
        return con

    return BudgetLedger(opener, cfg.budget_limit, settings=cfg.budget)


def _insert(
    con: duckdb.DuckDBPyConnection, into: str, rows: list[tuple[Any, ...]], *, replace: bool = False
) -> None:
    if rows:
        marks = ", ".join("?" for _ in rows[0])
        verb = "INSERT OR REPLACE" if replace else "INSERT"
        con.executemany(f"{verb} INTO {into} VALUES ({marks})", rows)


def _db_id(project: duckdb.DuckDBPyConnection) -> str:
    """Feste Kennung der Projekt-DB: Der Pfad ändert sich, wenn der Ordner verschoben wird."""
    row = project.execute("SELECT value FROM settings WHERE key = 'db_id'").fetchone()
    if row:
        return str(row[0])
    new = uuid.uuid4().hex
    project.execute("INSERT INTO settings (key, value) VALUES ('db_id', ?)", [new])
    return new


def adopt(con: duckdb.DuckDBPyConnection, project: duckdb.DuckDBPyConnection, slug: str) -> int:
    """Übernimmt neue Buchungen der Projekt-DB; liefert die Anzahl übernommener Zeilen."""
    newest = project.execute("SELECT COALESCE(MAX(id), 0) FROM token_usage").fetchone()
    last = int(newest[0]) if newest else 0
    if last == 0:
        return 0  # Normalfall: nie mit einer älteren Version genutzt
    marker = f"adopted:{_db_id(project)}"
    row = con.execute("SELECT value FROM settings WHERE key = ?", [marker]).fetchone()
    done = int(row[0]) if row else 0
    if last <= done:
        return 0
    used = con.execute("SELECT count(*) FROM token_usage").fetchone()
    empty = not used or used[0] == 0
    rows = project.execute(
        "SELECT id, ts, tokens, source, estimated, kind FROM token_usage"
        " WHERE id > ? AND ts > ? ORDER BY id",
        [done, utc_now() - KEEP],
    ).fetchall()
    con.begin()
    try:
        ids = sorted(
            r[0]
            for r in con.execute(
                "SELECT nextval('token_seq') FROM range(?)", [len(rows)]
            ).fetchall()
        )
        _insert(
            con,
            "token_usage (id, ts, tokens, source, estimated, kind)",
            [(new, *r[1:]) for new, r in zip(ids, rows, strict=True)],
        )
        _insert(
            con,
            f"booked_messages ({BOOKED})",
            project.execute(f"SELECT {BOOKED} FROM booked_messages").fetchall(),
            replace=True,
        )
        _insert(
            con,
            f"transcript_cursor ({CURSOR}, project)",
            [
                (*r, slug)
                for r in project.execute(f"SELECT {CURSOR} FROM transcript_cursor").fetchall()
            ],
            replace=True,
        )
        if empty:  # eine Kalibrierung gilt nur für genau den Bestand, auf dem sie beruht
            for name, total, offset, last_id, ts in project.execute(
                "SELECT window_name, used, offset_tokens, last_id, ts FROM budget_calibration"
            ).fetchall():
                known = [new for new, r in zip(ids, rows, strict=True) if r[0] <= last_id]
                con.execute(
                    "INSERT INTO budget_calibration"
                    " (window_name, used, offset_tokens, last_id, ts) VALUES (?, ?, ?, ?, ?)",
                    [name, total, offset, max(known, default=0), ts],
                )
        con.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            [marker, str(last)],
        )
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return len(rows)
