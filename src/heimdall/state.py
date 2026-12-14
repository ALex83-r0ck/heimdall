"""State & Budget Tracker: DuckDB-Ledger plus verwalteter Block in STATE.md."""

import math
from datetime import timedelta
from pathlib import Path

import duckdb

from heimdall.db import Clock, utc_now
from heimdall.models import Blocker, BudgetStatus, StateSnapshot, Step

BEGIN = "<!-- heimdall:begin -->"
END = "<!-- heimdall:end -->"
WINDOW_HOURS = 5


def estimate_tokens(text: str) -> int:
    """Grobe Schätzung (~4 Zeichen pro Token), deterministisch."""
    return math.ceil(len(text) / 4)


class BudgetLedger:
    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        budget_5h: int | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self._con = con
        self._budget = budget_5h
        self._clock = clock

    def add(self, tokens: int, source: str = "manual", *, estimated: bool = False) -> None:
        if tokens < 0:
            raise ValueError("tokens muss >= 0 sein")
        self._con.execute(
            "INSERT INTO token_usage (ts, tokens, source, estimated) VALUES (?, ?, ?, ?)",
            [self._clock(), tokens, source, estimated],
        )

    def _sum_since(self, delta: timedelta) -> int:
        row = self._con.execute(
            "SELECT COALESCE(SUM(tokens), 0) FROM token_usage WHERE ts > ?",
            [self._clock() - delta],
        ).fetchone()
        return int(row[0]) if row else 0

    def status(self) -> BudgetStatus:
        window = self._sum_since(timedelta(hours=WINDOW_HOURS))
        hour = self._sum_since(timedelta(hours=1))
        pace = self._budget // WINDOW_HOURS if self._budget else None
        return BudgetStatus(
            window_hours=WINDOW_HOURS,
            window_tokens=window,
            hour_tokens=hour,
            budget=self._budget,
            hourly_pace=pace,
            over_pace=pace is not None and hour > pace,
        )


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
        budget = f"{b.window_tokens} / {b.budget}" if b.budget else f"{b.window_tokens}"
        pace = f" (Pace {b.hourly_pace}/h{', ÜBERSCHRITTEN' if b.over_pace else ''})"
        lines += [
            "",
            "### Token-Budget",
            f"- Letzte {b.window_hours}h: {budget}",
            f"- Letzte Stunde: {b.hour_tokens}{pace if b.hourly_pace else ''}",
            END,
        ]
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
