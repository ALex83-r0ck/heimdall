"""State & Budget Tracker: DuckDB-Ledger plus verwalteter Block in STATE.md."""

import math
from datetime import datetime, timedelta
from pathlib import Path

import duckdb

from heimdall.config import TOKEN_KINDS, BudgetConfig
from heimdall.db import Clock, utc_now
from heimdall.models import Blocker, BudgetLevel, BudgetStatus, StateSnapshot, Step

BEGIN = "<!-- heimdall:begin -->"
END = "<!-- heimdall:end -->"
WINDOW_HOURS = 5


def estimate_tokens(text: str) -> int:
    """Grobe Schätzung (~4 Zeichen pro Token), deterministisch."""
    return math.ceil(len(text) / 4)


class BudgetLedger:
    """5h-Budget-Governor: gewichtetes Token-Ledger mit Ampel und Concurrency-Empfehlung."""

    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        budget_5h: int | None = None,
        clock: Clock = utc_now,
        settings: BudgetConfig | None = None,
    ) -> None:
        self._con = con
        self._settings = settings or BudgetConfig()
        self._budget = self._settings.limit_5h or budget_5h
        self._clock = clock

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
        self._con.execute(
            "INSERT INTO token_usage (ts, tokens, source, estimated, kind) VALUES (?, ?, ?, ?, ?)",
            [ts or self._clock(), tokens, source, estimated, kind],
        )

    def _weighted(self, start: datetime, end: datetime) -> int:
        weights = self._settings.weights
        cases = " ".join("WHEN ? THEN ?" for _ in weights)
        params: list[object] = [x for k, w in weights.items() for x in (k, w)]
        row = self._con.execute(
            f"SELECT COALESCE(SUM(tokens * CASE COALESCE(kind, 'input') {cases} ELSE 1.0 END), 0)"
            " FROM token_usage WHERE ts > ? AND ts <= ?",
            [*params, start, end],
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
        window, burn = sum(slices), slices[-1]
        limit = self._budget
        pace = limit // WINDOW_HOURS if limit else None
        over_pace = pace is not None and burn > pace * s.pace_factor
        pct = window / limit if limit else None
        level: BudgetLevel = "green"
        if pct is not None and pct >= s.critical_pct:
            level = "red"
        elif (pct is not None and pct >= s.warn_pct) or over_pace:
            level = "yellow"  # Stundenschwelle überschritten → Concurrency drosseln
        remaining = max(0, limit - window) if limit else None
        agents = {"green": s.agents_green, "yellow": s.agents_yellow, "red": s.agents_red}
        return BudgetStatus(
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
            max_parallel_agents=agents[level],
        )


LEVEL_LABEL = {"green": "GRÜN", "yellow": "GELB", "red": "ROT"}


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def budget_lines(b: BudgetStatus) -> list[str]:
    """Kompakte Budget-Zeilen für STATE.md und `heimdall budget`."""
    if b.budget:
        used = f"{_k(b.window_tokens)} / {_k(b.budget)} ({b.used_pct or 0:.0%})"
        head = (
            f"- Ampel: {LEVEL_LABEL[b.level]} – genutzt {used}, verbleibend {_k(b.remaining or 0)}"
        )
    else:
        head = (
            f"- Ampel: {LEVEL_LABEL[b.level]} – genutzt {_k(b.window_tokens)} (kein Limit gesetzt)"
        )
    pace = (
        f" (Pace {_k(b.hourly_pace)}/h{', ÜBERSCHRITTEN' if b.over_pace else ''})"
        if b.hourly_pace
        else ""
    )
    eta = f", erschöpft in ~{b.hours_to_exhaustion} h" if b.hours_to_exhaustion is not None else ""
    agents = b.max_parallel_agents
    advice = f"max_parallel_agents={agents}" + (" (pausieren)" if agents == 0 else "")
    return [
        head,
        f"- Burn-Rate: {_k(b.hour_tokens)}/h{pace}{eta}",
        f"- Stundenscheiben (alt→neu): {' | '.join(_k(x) for x in b.slices)}",
        f"- Empfehlung: {advice}",
    ]


class StateStore:
    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        state_file: Path,
        ledger: BudgetLedger,
        clock: Clock = utc_now,
    ) -> None:
        self._con = con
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

    def add_blocker(self, text: str) -> int:
        return self._insert_returning_id(
            "INSERT INTO blockers (ts, text) VALUES (?, ?) RETURNING id", [self._clock(), text]
        )

    def resolve_blocker(self, blocker_id: int) -> bool:
        row = self._con.execute(
            "UPDATE blockers SET resolved = TRUE WHERE id = ? AND NOT resolved RETURNING id",
            [blocker_id],
        ).fetchone()
        return row is not None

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
        block = self.render_block()
        text = self._file.read_text(encoding="utf-8") if self._file.exists() else "# STATE\n"
        start, end = text.find(BEGIN), text.find(END)
        if start != -1 and end > start:
            text = text[:start] + block + text[end + len(END) :]
        else:
            text = text.rstrip("\n") + "\n\n" + block + "\n"
        self._file.write_text(text, encoding="utf-8")
        return self._file
