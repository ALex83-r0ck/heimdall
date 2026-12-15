"""Token- & Latenz-Telemetrie im DuckDB-Ledger, Grundlage für `heimdall stats`."""

import math
from collections.abc import Iterable

import duckdb

from heimdall.db import Clock, utc_now
from heimdall.local_llm import Usage
from heimdall.models import GateResult, SmartResult, StatsSummary
from heimdall.state import BudgetLedger


class Telemetry:
    def __init__(self, con: duckdb.DuckDBPyConnection, clock: Clock = utc_now) -> None:
        self._con = con
        self._clock = clock

    def record_trims(self, results: Iterable[SmartResult], origin: str) -> None:
        for r in results:
            self._con.execute(
                "INSERT INTO trim_events"
                " (ts, origin, source, raw_chars, out_chars, latency_ms, fallback_reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    self._clock(),
                    origin,
                    r.source,
                    r.raw_chars,
                    r.out_chars,
                    r.latency_ms,
                    r.fallback_reason,
                ],
            )

    def record_gate(self, result: GateResult, origin: str) -> None:
        self._con.execute(
            "INSERT INTO gate_events (ts, origin, verdict, changed_lines) VALUES (?, ?, ?, ?)",
            [self._clock(), origin, result.verdict.value, result.changed_lines],
        )

    def record_local_run(
        self, kind: str, model: str, status: str, attempts: int, usage: Usage
    ) -> None:
        self._con.execute(
            "INSERT INTO local_runs"
            " (ts, kind, model, status, attempts, input_tokens, output_tokens, latency_ms)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [self._clock(), kind, model, status, attempts, *usage],
        )

    def stats(self, loop_threshold: int, ledger: BudgetLedger) -> StatsSummary:
        by_source = {
            str(src): int(n)
            for src, n in self._con.execute(
                "SELECT source, COUNT(*) FROM trim_events GROUP BY source ORDER BY source"
            ).fetchall()
        }
        row = self._con.execute(
            "SELECT COALESCE(SUM(raw_chars), 0), COALESCE(SUM(out_chars), 0),"
            " AVG(latency_ms) FILTER (WHERE source = 'ollama') FROM trim_events"
        ).fetchone()
        raw, out, latency = (int(row[0]), int(row[1]), row[2]) if row else (0, 0, None)
        loops = self._con.execute(
            "SELECT COUNT(*) FROM loop_events WHERE streak = ?", [loop_threshold]
        ).fetchone()
        gates = {
            str(v): int(n)
            for v, n in self._con.execute(
                "SELECT verdict, COUNT(*) FROM gate_events GROUP BY verdict ORDER BY verdict"
            ).fetchall()
        }
        local_runs = {
            f"{kind} {status}": int(n)
            for kind, status, n in self._con.execute(
                "SELECT kind, status, COUNT(*) FROM local_runs GROUP BY ALL ORDER BY ALL"
            ).fetchall()
        }
        # Gescheiterte Läufe haben keine Cloud-Arbeit ersetzt.
        local = self._con.execute(
            "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) FROM local_runs"
            " WHERE status != 'blocked'"
        ).fetchone()
        attempted = by_source.get("ollama", 0) + by_source.get("fallback", 0)
        return StatsSummary(
            logs_processed=sum(by_source.values()),
            by_source=by_source,
            raw_chars=raw,
            out_chars=out,
            # Token-Schätzung wie im Ledger (~4 Zeichen/Token).
            tokens_saved=max(0, math.ceil(raw / 4) - math.ceil(out / 4)),
            avg_ollama_latency_ms=int(latency) if latency is not None else None,
            fallback_rate=by_source.get("fallback", 0) / attempted if attempted else None,
            loops_detected=int(loops[0]) if loops else 0,
            gates=gates,
            window_tokens=ledger.status().window_tokens,
            local_runs=local_runs,
            local_tokens=int(local[0]) if local else 0,
        )


def format_stats(s: StatsSummary) -> str:
    def pct(value: float | None) -> str:
        return f"{value:.0%}" if value is not None else "–"

    sources = ", ".join(f"{k} {v}" for k, v in s.by_source.items()) or "–"
    gates = ", ".join(f"{k} {v}" for k, v in s.gates.items()) or "–"
    latency = f"{s.avg_ollama_latency_ms} ms" if s.avg_ollama_latency_ms is not None else "–"
    rows = [
        ("Logs verarbeitet", f"{s.logs_processed} ({sources})"),
        ("Zeichen roh → gekürzt", f"{s.raw_chars} → {s.out_chars}"),
        ("Eingesparte Tokens", f"~{s.tokens_saved}"),
        ("Ø Ollama-Latenz", latency),
        ("Fallback-Quote", pct(s.fallback_rate)),
        ("Erkannte Loops", str(s.loops_detected)),
        ("Gates", gates),
        ("Lokale Läufe", ", ".join(f"{k} {v}" for k, v in s.local_runs.items()) or "–"),
        ("Lokal statt Cloud", f"~{s.local_tokens} Tokens"),
        ("Token-Ledger (5h)", str(s.window_tokens)),
    ]
    width = max(len(k) for k, _ in rows)
    return "\n".join(["Heimdall-Bilanz", *(f"  {k:<{width}}  {v}" for k, v in rows)])
