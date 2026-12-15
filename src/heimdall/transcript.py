"""Inkrementelles Einlesen der Claude-Code-Transkripte (JSONL) für Budget & Context.

Echte Usage-Werte (input/output/cache_read/cache_write) werden pro Assistant-Nachricht
gebucht. Ein Byte-Cursor pro Datei liest nur neue, vollständige Zeilen; die Tabelle
`booked_messages` garantiert, dass jede message.id (auch aus verschachtelten Sidechains
und Sub-Agent-Dateien unter `<session>/subagents/`) genau einmal gebucht wird. Wächst
die Usage einer bereits gebuchten Nachricht nachträglich, wird nur das Delta gebucht.
Einträge älter als 8 Tage werden bereinigt (länger als das Wochenfenster).
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from heimdall.db import Clock, utc_now
from heimdall.models import SessionContext
from heimdall.state import BudgetLedger

USAGE_KINDS = {
    "input_tokens": "input",
    "output_tokens": "output",
    "cache_read_input_tokens": "cache_read",
    "cache_creation_input_tokens": "cache_write",
}
KINDS = tuple(USAGE_KINDS.values())
DEDUP_RETENTION = timedelta(days=8)


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC).replace(tzinfo=None) if parsed.tzinfo else parsed


def _usage(entry: dict[str, Any]) -> tuple[str, dict[str, int]] | None:
    if entry.get("type") != "assistant":
        return None
    message = entry.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
        return None
    mid = message.get("id") or entry.get("requestId") or entry.get("uuid")
    if not isinstance(mid, str):
        return None
    usage = message["usage"]
    counts = {
        kind: int(usage[key])
        for key, kind in USAGE_KINDS.items()
        if isinstance(usage.get(key), int) and usage[key] > 0
    }
    return mid, counts


def subagent_transcripts(path: Path) -> list[Path]:
    """Sub-Agent-Transkripte, die Claude Code neben der Session-Datei ablegt."""
    folder = path.parent / path.stem / "subagents"
    return sorted(folder.glob("*.jsonl")) if folder.is_dir() else []


class _Message:
    __slots__ = ("counts", "request_id", "sidechain", "ts")

    def __init__(self, ts: datetime | None, request_id: str | None, sidechain: bool) -> None:
        self.ts = ts
        self.request_id = request_id
        self.sidechain = sidechain
        self.counts: dict[str, int] = {}


def _read_new(
    con: duckdb.DuckDBPyConnection, key: str, path: Path
) -> tuple[bytes, int, tuple[Any, ...] | None]:
    row = con.execute(
        "SELECT path, offset_bytes, last_message_id, last_assistant_ts, context_tokens"
        " FROM transcript_cursor WHERE session = ?",
        [key],
    ).fetchone()
    offset = int(row[1]) if row and row[0] == str(path) else 0
    if not path.is_file():
        return b"", offset, row
    if path.stat().st_size < offset:  # Datei neu geschrieben → von vorn
        offset = 0
    with path.open("rb") as fh:
        fh.seek(offset)
        data = fh.read()
    end = data.rfind(b"\n")
    return (data[: end + 1] if end >= 0 else b""), offset, row


def _parse(chunk: bytes, force_sidechain: bool) -> dict[str, _Message]:
    # Eine Nachricht erscheint pro Content-Block erneut: Maximum je Usage-Art gewinnt.
    messages: dict[str, _Message] = {}
    for line in chunk.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        parsed = _usage(entry)
        if parsed is None:
            continue
        mid, counts = parsed
        rid = entry.get("requestId")
        msg = messages.get(mid)
        if msg is None:
            msg = messages[mid] = _Message(
                _ts(entry.get("timestamp")),
                rid if isinstance(rid, str) else None,
                force_sidechain or bool(entry.get("isSidechain")),
            )
        for kind, tokens in counts.items():
            msg.counts[kind] = max(msg.counts.get(kind, 0), tokens)
    return messages


def _book(
    con: duckdb.DuckDBPyConnection,
    ledger: BudgetLedger,
    session: str,
    mid: str,
    msg: _Message,
    now: datetime,
) -> bool:
    """Bucht nur das noch nicht erfasste Delta; True, wenn die Nachricht neu ist."""
    row = con.execute(
        f"SELECT {', '.join(KINDS)} FROM booked_messages WHERE message_id = ?", [mid]
    ).fetchone()
    before = dict(zip(KINDS, (int(v) for v in row), strict=True)) if row else {}
    after = {k: max(before.get(k, 0), msg.counts.get(k, 0)) for k in KINDS}
    for kind in KINDS:
        delta = after[kind] - before.get(kind, 0)
        if delta > 0:
            ledger.add(delta, "transcript", kind=kind, ts=msg.ts)
    if row is None:
        con.execute(
            "INSERT INTO booked_messages (message_id, request_id, session, sidechain,"
            f" {', '.join(KINDS)}, booked) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [mid, msg.request_id, session, msg.sidechain, *after.values(), now],
        )
        return True
    if after != before:
        con.execute(
            f"UPDATE booked_messages SET {', '.join(f'{k} = ?' for k in KINDS)}"
            " WHERE message_id = ?",
            [*after.values(), mid],
        )
    return False


def _ingest_file(
    con: duckdb.DuckDBPyConnection,
    ledger: BudgetLedger,
    session: str,
    key: str,
    path: Path,
    now: datetime,
    force_sidechain: bool,
) -> tuple[int, int, datetime | None, str | None]:
    chunk, offset, row = _read_new(con, key, path)
    same = bool(row and row[0] == str(path))
    last_id = row[2] if same and row else None
    last_ts = row[3] if same and row else None
    context = int(row[4]) if same and row else 0

    booked = 0
    for mid, msg in _parse(chunk, force_sidechain).items():
        booked += _book(con, ledger, session, mid, msg, now)
        if not msg.sidechain:  # Sub-Agent-Kontext zählt fürs Budget, nicht für die Session
            context = sum(msg.counts.values())
            last_ts = msg.ts or last_ts
        last_id = mid

    con.execute(
        "INSERT OR REPLACE INTO transcript_cursor (session, path, offset_bytes, last_message_id,"
        " last_assistant_ts, context_tokens, updated) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [key, str(path), offset + len(chunk), last_id, last_ts, context, now],
    )
    return booked, context, last_ts, last_id


def ingest(
    con: duckdb.DuckDBPyConnection,
    ledger: BudgetLedger,
    session: str,
    path: Path,
    clock: Clock = utc_now,
    project: str = "",
) -> SessionContext:
    """Bucht in einer Transaktion: Cursor und Verbrauch passen auch nach einem Abbruch zusammen."""
    now = clock()
    con.begin()
    try:
        con.execute("DELETE FROM booked_messages WHERE booked < ?", [now - DEDUP_RETENTION])
        booked, context, last_ts, _ = _ingest_file(con, ledger, session, session, path, now, False)
        for sub in subagent_transcripts(path):
            n, *_ = _ingest_file(con, ledger, session, f"{session}#{sub.stem}", sub, now, True)
            booked += n
        con.execute(
            "UPDATE transcript_cursor SET project = ? WHERE session = ?", [project, session]
        )
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return SessionContext(
        session=session,
        context_tokens=context,
        last_assistant_ts=last_ts,
        booked_messages=booked,
    )


def latest_context(
    con: duckdb.DuckDBPyConnection, project: str | None = None
) -> SessionContext | None:
    """Zuletzt aktive Session, mit `project` nur die dieses Projekts."""
    row = con.execute(
        "SELECT session, context_tokens, last_assistant_ts FROM transcript_cursor"
        " WHERE session NOT LIKE '%#%' AND (? IS NULL OR project = ?)"
        " ORDER BY updated DESC LIMIT 1",
        [project, project],
    ).fetchone()
    if not row:
        return None
    return SessionContext(session=row[0], context_tokens=int(row[1]), last_assistant_ts=row[2])
