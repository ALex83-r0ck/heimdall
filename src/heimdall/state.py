"""State & Budget Tracker: DuckDB-Ledger plus verwalteter Block in STATE.md."""

import math
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Literal, NamedTuple

import duckdb

from heimdall.config import TOKEN_KINDS, BudgetConfig
from heimdall.db import Clock, utc_now
from heimdall.models import (
    Blocker,
    BudgetLevel,
    BudgetStatus,
    StateSnapshot,
    Step,
    WeeklyStatus,
)

BEGIN = "<!-- heimdall:begin -->"
END = "<!-- heimdall:end -->"
WINDOW_HOURS = 5
BudgetWindow = Literal["5h", "weekly"]


def estimate_tokens(text: str) -> int:
    """Grobe Schätzung (~4 Zeichen pro Token), deterministisch."""
    return math.ceil(len(text) / 4)


def week_bounds(
    now: datetime, weekday: int, hour: int, tz: tzinfo | None = None
) -> tuple[datetime, datetime]:
    """Letzter und nächster Wochen-Reset als naive UTC; Wochentag/Stunde gelten in Ortszeit."""

    def at(day: date) -> datetime:
        local = datetime.combine(day, time(hour))
        aware = local.replace(tzinfo=tz) if tz else local.astimezone()
        return aware.astimezone(UTC).replace(tzinfo=None)

    today = now.replace(tzinfo=UTC).astimezone(tz).date()
    day = today - timedelta(days=(today.weekday() - weekday) % 7)
    if at(day) > now:
        day -= timedelta(days=7)
    return at(day), at(day + timedelta(days=7))


_AMOUNT = re.compile(r"(\d+(?:[.,]\d+)?)\s*([kKmM%]?)")


def parse_amount(text: str, limit: int | None) -> int:
    """`120000`, `120k`, `1.2M` oder `45%` (Prozent nur mit gesetztem Limit)."""
    match = _AMOUNT.fullmatch(text.strip().replace("_", ""))
    if not match:
        raise ValueError(f"ungültige Menge {text!r} (z. B. 120000, 120k, 1.2M oder 45%)")
    value, unit = float(match.group(1).replace(",", ".")), match.group(2).lower()
    if unit == "%":
        if not limit:
            raise ValueError("Prozentangabe braucht ein gesetztes Limit (limit_5h/weekly_…)")
        return round(limit * value / 100)
    return round(value * {"": 1, "k": 1_000, "m": 1_000_000}[unit])


class _Calibration(NamedTuple):
    used: int
    offset: int
    last_id: int
    ts: datetime


class BudgetLedger:
    """Budget-Governor (5h + Woche): gewichtetes Ledger mit Ampel und Concurrency-Empfehlung."""

    def __init__(
        self,
        con: duckdb.DuckDBPyConnection | Callable[[], duckdb.DuckDBPyConnection],
        budget_5h: int | None = None,
        clock: Clock = utc_now,
        settings: BudgetConfig | None = None,
        tz: tzinfo | None = None,  # None = Systemzeitzone
    ) -> None:
        """`con` als Funktion: die DB wird erst beim ersten Zugriff geöffnet (siehe `close`)."""
        self._opener = con if callable(con) else None
        self._open = None if callable(con) else con
        self._tz = tz
        self._settings = settings or BudgetConfig()
        self._budget = self._settings.limit_5h or budget_5h
        self._clock = clock

    @property
    def con(self) -> duckdb.DuckDBPyConnection:
        if self._open is None:
            assert self._opener is not None
            self._open = self._opener()
        return self._open

    def close(self) -> None:
        """Schließt nur eine selbst geöffnete Verbindung."""
        if self._opener is not None and self._open is not None:
            self._open.close()
            self._open = None

    def add(
        self,
        tokens: int,
        source: str = "manual",
        *,
        estimated: bool = False,
        kind: str = "input",
        ts: datetime | None = None,
    ) -> None:
        if tokens < 0:
            raise ValueError("tokens muss >= 0 sein")
        if kind not in TOKEN_KINDS:
            raise ValueError(f"kind muss einer von {TOKEN_KINDS} sein")
        self.con.execute(
            "INSERT INTO token_usage (ts, tokens, source, estimated, kind) VALUES (?, ?, ?, ?, ?)",
            [ts or self._clock(), tokens, source, estimated, kind],
        )

    def limit(self, window: BudgetWindow) -> int | None:
        return self._budget if window == "5h" else self._settings.weekly_token_limit

    def _window_start(self, window: BudgetWindow, now: datetime) -> datetime:
        if window == "5h":
            return now - timedelta(hours=WINDOW_HOURS)
        s = self._settings
        return week_bounds(now, s.weekly_reset_weekday, s.weekly_reset_hour, self._tz)[0]

    def calibrate(self, window: BudgetWindow, used: int) -> None:
        """Setzt den Gesamtverbrauch des Fensters auf `used` (inkl. externer Sessions)."""
        if used < 0:
            raise ValueError("Verbrauch muss >= 0 sein")
        now = self._clock()
        row = self.con.execute("SELECT COALESCE(MAX(id), 0) FROM token_usage").fetchone()
        last_id = int(row[0]) if row else 0
        measured = self._weighted(self._window_start(window, now), now)
        self.con.execute(
            "INSERT OR REPLACE INTO budget_calibration"
            " (window_name, used, offset_tokens, last_id, ts) VALUES (?, ?, ?, ?, ?)",
            [window, used, used - measured, last_id, now],
        )

    def clear_calibration(self) -> None:
        self.con.execute("DELETE FROM budget_calibration")

    def _used(self, window: BudgetWindow, now: datetime) -> tuple[int, int]:
        """(Verbrauch, aktiver Offset). Die Kalibrierung verfällt mit ihrem Fenster."""
        start = self._window_start(window, now)
        row = self.con.execute(
            "SELECT used, offset_tokens, last_id, ts FROM budget_calibration WHERE window_name = ?",
            [window],
        ).fetchone()
        cal = _Calibration(*row) if row else None
        if cal is None or not start < cal.ts <= now:
            return self._weighted(start, now), 0
        # Nachgebuchte ältere Nachrichten (id > last_id) stecken bereits in `used`.
        before = self._weighted(start, cal.ts, max_id=cal.last_id)
        if cal.offset >= 0:
            before += cal.offset
        else:  # nach unten korrigiert: Messwert anteilig skalieren
            before = round(before * cal.used / (cal.used - cal.offset))
        return before + self._weighted(cal.ts, now), cal.offset

    def _level(self, pct: float | None) -> BudgetLevel:
        if pct is None or pct < self._settings.warn_pct:
            return "green"
        return "red" if pct >= self._settings.critical_pct else "yellow"

    def _weekly(self, now: datetime) -> WeeklyStatus:
        s = self._settings
        used, offset = self._used("weekly", now)
        limit = s.weekly_token_limit
        pct = used / limit if limit else None
        return WeeklyStatus(
            tokens=used,
            limit=limit,
            used_pct=pct,
            remaining=max(0, limit - used) if limit else None,
            level=self._level(pct),
            offset=offset,
            resets_at=week_bounds(now, s.weekly_reset_weekday, s.weekly_reset_hour, self._tz)[1],
        )

    def _relief_at(self, now: datetime) -> datetime | None:
        row = self.con.execute(
            "SELECT MIN(ts) FROM token_usage WHERE ts > ? AND ts <= ? AND tokens > 0",
            [now - timedelta(hours=WINDOW_HOURS), now],
        ).fetchone()
        return row[0] + timedelta(hours=WINDOW_HOURS) if row and row[0] else None

    def _weighted(self, start: datetime, end: datetime, max_id: int | None = None) -> int:
        weights = self._settings.weights
        cases = " ".join("WHEN ? THEN ?" for _ in weights)
        params: list[object] = [x for k, w in weights.items() for x in (k, w)]
        row = self.con.execute(
            f"SELECT COALESCE(SUM(tokens * CASE COALESCE(kind, 'input') {cases} ELSE 1.0 END), 0)"
            " FROM token_usage WHERE ts > ? AND ts <= ? AND (? IS NULL OR id <= ?)",
            [*params, start, end, max_id, max_id],
        ).fetchone()
        return round(float(row[0])) if row else 0

    def status(self) -> BudgetStatus:
        s = self._settings
        now = self._clock()
        hour = timedelta(hours=1)
        slices = [
            self._weighted(now - (i + 1) * hour, now - i * hour)
            for i in reversed(range(WINDOW_HOURS))
        ]
        used, offset = self._used("5h", now)
        window, burn = used, slices[-1]
        limit = self._budget
        pace = limit // WINDOW_HOURS if limit else None
        over_pace = pace is not None and burn > pace * s.pace_factor
        pct = window / limit if limit else None
        level = self._level(pct)
        if level == "green" and over_pace:
            level = "yellow"  # Stundenschwelle überschritten → Concurrency drosseln
        remaining = max(0, limit - window) if limit else None
        agents = {"green": s.agents_green, "yellow": s.agents_yellow, "red": s.agents_red}
        status = BudgetStatus(
            window_hours=WINDOW_HOURS,
            window_tokens=window,
            hour_tokens=burn,
            budget=limit,
            hourly_pace=pace,
            over_pace=over_pace,
            level=level,
            used_pct=pct,
            remaining=remaining,
            slices=slices,
            hours_to_exhaustion=(
                round(remaining / burn, 1) if remaining is not None and burn else None
            ),
            offset=offset,
            relief_at=self._relief_at(now),
            weekly=self._weekly(now),
        )
        return status.model_copy(update={"max_parallel_agents": agents[status.effective_status]})


LEVEL_LABEL = {"green": "GRÜN", "yellow": "GELB", "red": "ROT"}


def format_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")


def local_label(ts: datetime) -> str:
    """Naive UTC → z. B. `Mo 14.12. 00:00` in Ortszeit."""
    local = ts.replace(tzinfo=UTC).astimezone()
    return f"{WEEKDAYS[local.weekday()]} {local:%d.%m. %H:%M}"


def _weekly_line(w: WeeklyStatus) -> str:
    used = (
        f"{format_tokens(w.tokens)} / {format_tokens(w.limit)} ({w.used_pct or 0:.0%})"
        if w.limit
        else format_tokens(w.tokens)
    )
    rest = f"verbleibend {format_tokens(w.remaining or 0)}" if w.limit else "kein Limit gesetzt"
    return (
        f"- Woche: {LEVEL_LABEL[w.level]} – genutzt {used}, {rest},"
        f" Reset {local_label(w.resets_at)}"
    )


def budget_lines(b: BudgetStatus) -> list[str]:
    """Kompakte Budget-Zeilen für STATE.md und `heimdall budget`."""
    label = LEVEL_LABEL[b.effective_status]
    if b.budget:
        used = (
            f"{format_tokens(b.window_tokens)} / {format_tokens(b.budget)} ({b.used_pct or 0:.0%})"
        )
        head = f"- Ampel: {label} – genutzt {used}, verbleibend {format_tokens(b.remaining or 0)}"
    else:
        head = f"- Ampel: {label} – genutzt {format_tokens(b.window_tokens)} (kein Limit gesetzt)"
    pace = (
        f" (Pace {format_tokens(b.hourly_pace)}/h{', ÜBERSCHRITTEN' if b.over_pace else ''})"
        if b.hourly_pace
        else ""
    )
    eta = f", erschöpft in ~{b.hours_to_exhaustion} h" if b.hours_to_exhaustion is not None else ""
    agents = b.max_parallel_agents
    advice = f"max_parallel_agents={agents}" + (" (pausieren)" if agents == 0 else "")
    return [
        head,
        *([_weekly_line(b.weekly)] if b.weekly else []),
        f"- Burn-Rate: {format_tokens(b.hour_tokens)}/h{pace}{eta}",
        f"- Stundenscheiben (alt→neu): {' | '.join(format_tokens(x) for x in b.slices)}",
        f"- Empfehlung: {advice}",
    ]


class StateStore:
    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        state_file: Path,
        ledger: BudgetLedger,
        clock: Clock = utc_now,
        *,
        managed: bool = True,
    ) -> None:
        """`managed=False`: STATE.md wird nie geschrieben (Projekt nicht eingerichtet)."""
        self._con = con
        self._managed = managed
        self._file = state_file
        self._ledger = ledger
        self._clock = clock

    # --- Mutationen --------------------------------------------------------

    def set_phase(self, name: str) -> None:
        self._con.execute(
            "INSERT OR REPLACE INTO phase (id, name, ts) VALUES (1, ?, ?)", [name, self._clock()]
        )

    def add_step(self, text: str) -> int:
        return self._insert_returning_id(
            "INSERT INTO steps (ts, phase, text) VALUES (?, ?, ?) RETURNING id",
            [self._clock(), self.phase(), text],
        )

    def add_blocker(self, text: str, session: str | None = None) -> int:
        """`session`: LoopGuard-Serie, die den Blocker ausgelöst hat."""
        return self._insert_returning_id(
            "INSERT INTO blockers (ts, text, session) VALUES (?, ?, ?) RETURNING id",
            [self._clock(), text, session],
        )

    def resolve_blocker(self, blocker_id: int) -> bool:
        row = self._con.execute(
            "UPDATE blockers SET resolved = TRUE WHERE id = ? AND NOT resolved RETURNING id",
            [blocker_id],
        ).fetchone()
        return row is not None

    def blocker_session(self, blocker_id: int) -> str | None:
        row = self._con.execute(
            "SELECT session FROM blockers WHERE id = ?", [blocker_id]
        ).fetchone()
        return row[0] if row else None

    def _insert_returning_id(self, sql: str, params: list[object]) -> int:
        row = self._con.execute(sql, params).fetchone()
        assert row is not None
        return int(row[0])

    # --- Abfragen ----------------------------------------------------------

    def phase(self) -> str | None:
        row = self._con.execute("SELECT name FROM phase WHERE id = 1").fetchone()
        return str(row[0]) if row else None

    def snapshot(self, step_limit: int = 10) -> StateSnapshot:
        steps = [
            Step(id=r[0], ts=r[1], phase=r[2], text=r[3])
            for r in self._con.execute(
                "SELECT id, ts, phase, text FROM steps ORDER BY id DESC LIMIT ?", [step_limit]
            ).fetchall()
        ]
        blockers = [
            Blocker(id=r[0], ts=r[1], text=r[2])
            for r in self._con.execute(
                "SELECT id, ts, text FROM blockers WHERE NOT resolved ORDER BY id"
            ).fetchall()
        ]
        return StateSnapshot(
            phase=self.phase(),
            steps=list(reversed(steps)),
            blockers=blockers,
            budget=self._ledger.status(),
        )

    # --- STATE.md ----------------------------------------------------------

    def render_block(self) -> str:
        s = self.snapshot()
        b = s.budget
        lines = [BEGIN, "## Heimdall (automatisch gepflegt)", "", f"**Phase:** {s.phase or '–'}"]
        lines += ["", "### Offene Blocker"]
        lines += [f"- [#{x.id}] {x.ts:%Y-%m-%d %H:%M} UTC – {x.text}" for x in s.blockers] or [
            "- keine"
        ]
        lines += ["", "### Letzte Schritte"]
        lines += [f"- {x.ts:%Y-%m-%d %H:%M} – {x.text}" for x in s.steps] or ["- keine"]
        lines += ["", "### Token-Budget (5h)", *budget_lines(b)]
        lines += [END]
        return "\n".join(lines)

    def render(self) -> Path:
        """Ersetzt den verwalteten Block in STATE.md; übriger Inhalt bleibt unberührt."""
        if not self._managed:
            return self._file
        block = self.render_block()
        text = self._file.read_text(encoding="utf-8") if self._file.exists() else "# STATE\n"
        start, end = text.find(BEGIN), text.find(END)
        if start != -1 and end > start:
            text = text[:start] + block + text[end + len(END) :]
        else:
            text = text.rstrip("\n") + "\n\n" + block + "\n"
        self._file.write_text(text, encoding="utf-8")
        return self._file
