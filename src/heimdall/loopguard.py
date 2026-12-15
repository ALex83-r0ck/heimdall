"""LoopGuard: erkennt identische Fehler/Änderungen ohne Fortschritt per Hash.

Zwei Hash-Ketten pro Session: deterministisch (Rohtext-Signatur) und semantisch
(Ollama-`normalized_signature`). Ein Loop gilt, sobald eine der beiden Ketten die
Schwelle erreicht – so greift der Guard auch, wenn Lauf 1 über Ollama und Lauf 2
über den Fallback lief.
"""

import contextlib
import hashlib
import re
from typing import Literal, NamedTuple

import duckdb

from heimdall.db import Clock, utc_now
from heimdall.models import LoopEvent, LoopStatus, LoopVerdict
from heimdall.state import StateStore

PROGRESS = "__progress__"
MatchedBy = Literal["deterministic", "semantic", "both"]
_HEX = re.compile(r"0x[0-9a-fA-F]+")
_WS = re.compile(r"\s+")


def _normalize(value: str) -> str:
    # Speicheradressen variieren zwischen Läufen, sind aber kein Fortschritt.
    return _WS.sub(" ", _HEX.sub("0x?", value)).strip()


def _digest(*parts: str) -> str:
    raw = "\x1f".join(_normalize(p) for p in parts)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def event_hash(event: LoopEvent) -> str:
    return _digest(event.session, event.tool_name, event.target, event.error_signature)


def semantic_hash(event: LoopEvent) -> str | None:
    if not event.semantic_signature:
        return None
    return _digest(event.session, event.tool_name, event.target, "sem:" + event.semantic_signature)


class _Last(NamedTuple):
    det_hash: str
    det_streak: int
    sem_hash: str | None
    sem_streak: int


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

    def _last(self, session: str) -> _Last | None:
        row = self._con.execute(
            "SELECT hash, COALESCE(det_streak, streak), sem_hash, COALESCE(sem_streak, 0)"
            " FROM loop_events WHERE session = ? ORDER BY id DESC LIMIT 1",
            [session],
        ).fetchone()
        if not row:
            return None
        return _Last(str(row[0]), int(row[1]), row[2], int(row[3]))

    def _insert(
        self, event: LoopEvent, det: str, sem: str | None, det_streak: int, sem_streak: int
    ) -> None:
        self._con.execute(
            "INSERT INTO loop_events (ts, session, tool_name, target, error_signature,"
            " semantic_signature, hash, sem_hash, streak, det_streak, sem_streak)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                self._clock(),
                event.session,
                event.tool_name,
                event.target,
                event.error_signature,
                event.semantic_signature,
                det,
                sem,
                max(det_streak, sem_streak),
                det_streak,
                sem_streak,
            ],
        )

    def record(self, event: LoopEvent) -> LoopVerdict:
        det, sem = event_hash(event), semantic_hash(event)
        last = self._last(event.session)
        det_streak = last.det_streak + 1 if last and last.det_hash == det else 1
        sem_streak = 0
        if sem is not None:
            sem_streak = last.sem_streak + 1 if last and last.sem_hash == sem else 1
        self._insert(event, det, sem, det_streak, sem_streak)

        t = self._threshold
        streak = max(det_streak, sem_streak)
        by_det, by_sem = det_streak >= t, sem_streak >= t
        matched_by: MatchedBy | None = None
        if by_det or by_sem:
            matched_by = "both" if by_det and by_sem else "deterministic" if by_det else "semantic"
        if matched_by and streak == t and self._state:
            self._state.add_blocker(self._blocker_text(event, streak), event.session)
            # Budget-DB gesperrt: STATE.md wird beim nächsten Schreiben nachgezogen.
            with contextlib.suppress(duckdb.IOException):
                self._state.render()
        return LoopVerdict(
            status=LoopStatus.BLOCKED if matched_by else LoopStatus.OK,
            hash=det,
            streak=streak,
            threshold=t,
            det_streak=det_streak,
            sem_streak=sem_streak,
            matched_by=matched_by,
        )

    @staticmethod
    def _blocker_text(event: LoopEvent, streak: int) -> str:
        target = f" @ {event.target}" if event.target else ""
        signature = event.semantic_signature or event.error_signature
        error = f": {signature[:160]}" if signature else ""
        return f"LoopGuard {streak}× ohne Fortschritt – {event.tool_name}{target}{error}"

    def is_blocked(self, session: str) -> bool:
        last = self._last(session)
        return last is not None and max(last.det_streak, last.sem_streak) >= self._threshold

    def progress(self, session: str = "") -> None:
        """Markiert Fortschritt und setzt die Serien der Session zurück."""
        self._insert(LoopEvent(tool_name=PROGRESS, session=session), PROGRESS, None, 0, 0)

    def reset_all(self) -> int:
        """Setzt die Serien aller Sessions zurück; liefert die Anzahl der Sessions."""
        rows = self._con.execute("SELECT DISTINCT session FROM loop_events").fetchall()
        for (session,) in rows:
            self.progress(str(session))
        return len(rows)
