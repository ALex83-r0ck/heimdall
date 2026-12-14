"""LoopGuard: erkennt identische Fehler/Änderungen ohne Fortschritt per Hash."""

import hashlib
import re

import duckdb

from heimdall.db import Clock, utc_now
from heimdall.models import LoopEvent, LoopStatus, LoopVerdict
from heimdall.state import StateStore

PROGRESS = "__progress__"
_HEX = re.compile(r"0x[0-9a-fA-F]+")
_WS = re.compile(r"\s+")


def _normalize(value: str) -> str:
    # Speicheradressen variieren zwischen Läufen, sind aber kein Fortschritt.
    return _WS.sub(" ", _HEX.sub("0x?", value)).strip()


def event_hash(event: LoopEvent) -> str:
    raw = "\x1f".join(
        _normalize(p) for p in (event.session, event.tool_name, event.target, event.error_signature)
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


class LoopGuard:
    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        threshold: int = 2,
        state: StateStore | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self._con = con
        self._threshold = threshold
        self._state = state
        self._clock = clock

    def _last(self, session: str) -> tuple[str, int] | None:
        row = self._con.execute(
            "SELECT hash, streak FROM loop_events WHERE session = ? ORDER BY id DESC LIMIT 1",
            [session],
        ).fetchone()
        return (str(row[0]), int(row[1])) if row else None

    def _insert(self, event: LoopEvent, digest: str, streak: int) -> None:
        self._con.execute(
            "INSERT INTO loop_events"
            " (ts, session, tool_name, target, error_signature, hash, streak)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                self._clock(),
                event.session,
                event.tool_name,
                event.target,
                event.error_signature,
                digest,
                streak,
            ],
        )

    def record(self, event: LoopEvent) -> LoopVerdict:
        digest = event_hash(event)
        last = self._last(event.session)
        streak = last[1] + 1 if last and last[0] == digest else 1
        self._insert(event, digest, streak)
        status = LoopStatus.BLOCKED if streak >= self._threshold else LoopStatus.OK
        if status is LoopStatus.BLOCKED and streak == self._threshold and self._state:
            target = f" @ {event.target}" if event.target else ""
            error = f": {event.error_signature[:160]}" if event.error_signature else ""
            self._state.add_blocker(
                f"LoopGuard {streak}× ohne Fortschritt – {event.tool_name}{target}{error}"
            )
            self._state.render()
        return LoopVerdict(status=status, hash=digest, streak=streak, threshold=self._threshold)

    def progress(self, session: str = "") -> None:
        """Markiert Fortschritt und setzt die Serie der Session zurück."""
        self._insert(LoopEvent(tool_name=PROGRESS, session=session), PROGRESS, 0)
