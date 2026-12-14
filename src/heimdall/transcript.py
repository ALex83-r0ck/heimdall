"""Inkrementelles Einlesen der Claude-Code-Transkripte (JSONL) für Budget & Context.

Echte Usage-Werte (input/output/cache_read/cache_write) werden pro Assistant-Nachricht
gebucht. Ein Byte-Cursor pro Session verhindert Doppelbuchungen; nur vollständige
Zeilen werden gelesen.
"""

import json
from datetime import UTC, datetime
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
    mid = message.get("id") or entry.get("uuid")
    if not isinstance(mid, str):
        return None
    usage = message["usage"]
    counts = {
        kind: int(usage[key])
        for key, kind in USAGE_KINDS.items()
        if isinstance(usage.get(key), int) and usage[key] > 0
    }
    return mid, counts


def ingest(
    con: duckdb.DuckDBPyConnection,
    ledger: BudgetLedger,
    session: str,
    path: Path,
    clock: Clock = utc_now,
) -> SessionContext:
    row = con.execute(
        "SELECT path, offset_bytes, last_message_id, last_assistant_ts, context_tokens"
        " FROM transcript_cursor WHERE session = ?",
        [session],
    ).fetchone()
    offset, last_id, last_ts, context = 0, None, None, 0
    if row and row[0] == str(path):
        offset, last_id, last_ts, context = int(row[1]), row[2], row[3], int(row[4])

    data = b""
    if path.is_file():
        size = path.stat().st_size
        if size < offset:  # Datei neu geschrieben → von vorn
            offset, last_id = 0, None
        with path.open("rb") as fh:
            fh.seek(offset)
            data = fh.read()
    end = data.rfind(b"\n")
    chunk = data[: end + 1] if end >= 0 else b""

    # Eine Nachricht erscheint pro Content-Block erneut: letzte Usage je ID gewinnt.
    messages: dict[str, tuple[datetime | None, dict[str, int], bool]] = {}
    for line in chunk.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        parsed = _usage(entry)
        if parsed is None or parsed[0] == last_id:
            continue
        mid, counts = parsed
        messages[mid] = (_ts(entry.get("timestamp")), counts, bool(entry.get("isSidechain")))

    for mid, (ts, counts, sidechain) in messages.items():
        for kind, tokens in counts.items():
            ledger.add(tokens, "transcript", kind=kind, ts=ts)
        if not sidechain:  # Sub-Agent-Kontext zählt fürs Budget, nicht für die Session
            context = sum(counts.values())
            last_ts = ts or last_ts
        last_id = mid

    con.execute(
        "INSERT OR REPLACE INTO transcript_cursor (session, path, offset_bytes, last_message_id,"
        " last_assistant_ts, context_tokens, updated) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [session, str(path), offset + len(chunk), last_id, last_ts, context, clock()],
    )
    return SessionContext(
        session=session,
        context_tokens=context,
        last_assistant_ts=last_ts,
        booked_messages=len(messages),
    )


def latest_context(con: duckdb.DuckDBPyConnection) -> SessionContext | None:
    row = con.execute(
        "SELECT session, context_tokens, last_assistant_ts FROM transcript_cursor"
        " ORDER BY updated DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None
    return SessionContext(session=row[0], context_tokens=int(row[1]), last_assistant_ts=row[2])
