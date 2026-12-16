"""`heimdall report`: Lohnt sich Heimdall? Nutzen je Funktion im Verhältnis zum Verbrauch.

Liest alle Heimdall-Datenbanken nur lesend: das gemeinsame Budget (`~/.heimdall/heimdall.duckdb`),
die Daten nicht eingerichteter Projekte (`~/.heimdall/projects/*/`) und die eingerichteten
Projekte, die Heimdall kennt. Urteile folgen festen Schwellen, die im Bericht stehen.
"""

import math
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import duckdb
from pydantic import BaseModel

from heimdall.config import global_dir, is_project
from heimdall.db import utc_now
from heimdall.state import format_tokens

Verdict = Literal["lohnt", "lohnt nicht", "unklar", "zu wenig Daten", "nicht genutzt"]

MIN_SESSIONS = 3  # darunter ist jede Aussage Zufall
TRIM_MIN_SHARE = 0.01  # Trimmer lohnt ab 1 % der neu verarbeiteten Tokens …
TRIM_MIN_TOKENS = 50_000  # … oder ab 50k Tokens absolut
LOCAL_MIN_RUNS = 3
LOCAL_MIN_SUCCESS = 0.5


class Usage(BaseModel):
    sessions: int = 0
    messages: int = 0
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    by_project: dict[str, int] = {}

    @property
    def fresh(self) -> int:
        """Neu verarbeitete Tokens (ohne Cache-Lesen): darauf wirkt jede Kürzung zuerst."""
        return self.input + self.cache_write + self.output


class Finding(BaseModel):
    feature: str
    verdict: Verdict
    facts: list[str]
    reason: str


class Report(BaseModel):
    since: datetime
    days: int
    databases: list[str]
    usage: Usage
    findings: list[Finding]


def _q(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any]) -> list[tuple[Any, ...]]:
    try:
        return con.execute(sql, params).fetchall()
    except duckdb.CatalogException:  # ältere DB ohne diese Tabelle
        return []


def project_dbs(known_projects: Iterable[Path] = ()) -> list[Path]:
    found = sorted((global_dir() / "projects").glob("*/heimdall.duckdb"))
    for root in known_projects:
        db = root / ".heimdall" / "heimdall.duckdb"
        if is_project(root) and db.is_file() and db not in found:
            found.append(db)
    return found


def _usage(since: datetime) -> Usage:
    path = global_dir() / "heimdall.duckdb"
    usage = Usage()
    if not path.is_file():
        return usage
    con = duckdb.connect(str(path), read_only=True)
    try:
        row = _q(
            con,
            "SELECT COUNT(DISTINCT session), COUNT(*), COALESCE(SUM(input), 0),"
            " COALESCE(SUM(output), 0), COALESCE(SUM(cache_read), 0),"
            " COALESCE(SUM(cache_write), 0) FROM booked_messages WHERE booked >= ?",
            [since],
        )
        if row:
            s, m, i, o, cr, cw = (int(v) for v in row[0])
            usage = Usage(sessions=s, messages=m, input=i, output=o, cache_read=cr, cache_write=cw)
        usage.by_project = {
            str(project or "–"): int(tokens)
            for project, tokens in _q(
                con,
                "SELECT c.project, SUM(b.input + b.output + b.cache_write)"
                " FROM booked_messages b LEFT JOIN transcript_cursor c USING (session)"
                " WHERE b.booked >= ? GROUP BY 1 ORDER BY 2 DESC",
                [since],
            )
        }
    finally:
        con.close()
    return usage


class _Totals(BaseModel):
    trims: int = 0
    trim_ollama: int = 0
    trim_fallback: int = 0
    raw_chars: int = 0
    out_chars: int = 0
    trim_latency_ms: list[int] = []
    loops: int = 0
    loop_blockers: int = 0
    loop_blockers_resolved: int = 0
    gates: dict[str, int] = {}
    stop_red: int = 0
    local: dict[str, list[tuple[str, int, int]]] = {}  # kind → (status, tokens, latency)
    rollovers: int = 0


def _collect(dbs: list[Path], since: datetime, threshold: int) -> tuple[_Totals, list[str]]:
    t = _Totals()
    used: list[str] = []
    for path in dbs:
        try:
            con = duckdb.connect(str(path), read_only=True)
        except duckdb.Error:
            continue  # gesperrt oder kaputt: lieber Lücke als Absturz
        used.append(str(path))
        try:
            for source, raw, out, latency in _q(
                con,
                "SELECT source, raw_chars, out_chars, latency_ms FROM trim_events WHERE ts >= ?",
                [since],
            ):
                t.trims += 1
                t.raw_chars += int(raw)
                t.out_chars += int(out)
                if source == "ollama":
                    t.trim_ollama += 1
                    if latency is not None:
                        t.trim_latency_ms.append(int(latency))
                elif source == "fallback":
                    t.trim_fallback += 1
            rows = _q(
                con,
                "SELECT COUNT(*) FROM loop_events WHERE ts >= ? AND streak = ?",
                [since, threshold],
            )
            t.loops += int(rows[0][0]) if rows else 0
            for resolved, n in _q(
                con,
                "SELECT resolved, COUNT(*) FROM blockers WHERE ts >= ? AND session IS NOT NULL"
                " GROUP BY 1",
                [since],
            ):
                t.loop_blockers += int(n)
                if resolved:
                    t.loop_blockers_resolved += int(n)
            for origin, verdict, n in _q(
                con,
                "SELECT origin, verdict, COUNT(*) FROM gate_events WHERE ts >= ? GROUP BY 1, 2",
                [since],
            ):
                key = str(verdict)
                t.gates[key] = t.gates.get(key, 0) + int(n)
                if origin == "hook:stop" and key == "BUILD_FAILED":
                    t.stop_red += int(n)
            for kind, status, tokens, latency in _q(
                con,
                "SELECT kind, status, input_tokens + output_tokens, latency_ms FROM local_runs"
                " WHERE ts >= ?",
                [since],
            ):
                t.local.setdefault(str(kind), []).append((str(status), int(tokens), int(latency)))
            rows = _q(
                con, "SELECT COUNT(*) FROM steps WHERE ts >= ? AND text LIKE 'Rollover%'", [since]
            )
            t.rollovers += int(rows[0][0]) if rows else 0
        finally:
            con.close()
    return t, used


def _tokens(chars: int) -> int:
    return math.ceil(chars / 4)  # wie im Ledger: ~4 Zeichen je Token


def _trim_finding(t: _Totals, usage: Usage) -> Finding:
    saved = max(0, _tokens(t.raw_chars) - _tokens(t.out_chars))
    share = saved / usage.fresh if usage.fresh else None
    facts = [
        f"{t.trims} Ausgaben gekürzt, ~{format_tokens(saved)} Tokens eingespart"
        + (f" ({share:.1%} der neu verarbeiteten Tokens)" if share is not None else ""),
    ]
    if t.trim_ollama or t.trim_fallback:
        avg = sum(t.trim_latency_ms) / len(t.trim_latency_ms) if t.trim_latency_ms else 0
        facts.append(
            f"Ollama-Verdichtung {t.trim_ollama}× (Ø {avg / 1000:.1f} s),"
            f" Fallback {t.trim_fallback}×"
        )
    if t.trims == 0:
        return Finding(
            feature="Log-Kürzung",
            verdict="nicht genutzt",
            facts=facts,
            reason="Keine Ausgabe war lang genug zum Kürzen.",
        )
    if t.trims < 5 or usage.sessions < MIN_SESSIONS:
        return Finding(
            feature="Log-Kürzung",
            verdict="zu wenig Daten",
            facts=facts,
            reason="Unter 5 Kürzungen oder 3 Sessions ist das Ergebnis Zufall.",
        )
    if saved >= TRIM_MIN_TOKENS or (share is not None and share >= TRIM_MIN_SHARE):
        return Finding(
            feature="Log-Kürzung",
            verdict="lohnt",
            facts=facts,
            reason="Über 1 % der neuen Tokens oder über 50k gespart; Cache-Lesen "
            "späterer Runden ist dabei noch nicht mitgezählt.",
        )
    return Finding(
        feature="Log-Kürzung",
        verdict="lohnt nicht",
        facts=facts,
        reason="Unter 1 % und unter 50k – kostet kaum etwas, bringt aber auch kaum etwas.",
    )


def _loop_finding(t: _Totals) -> Finding:
    facts = [
        f"{t.loops} Wiederholungs-Serien erkannt, {t.loop_blockers} Blocker daraus, "
        f"davon {t.loop_blockers_resolved} als behoben markiert"
    ]
    if t.loops == 0:
        return Finding(
            feature="LoopGuard",
            verdict="nicht genutzt",
            facts=facts,
            reason="Nicht ausgelöst. Kostet nichts; ob er wirkt, zeigt erst ein Loop.",
        )
    return Finding(
        feature="LoopGuard",
        verdict="unklar",
        facts=facts,
        reason="Ob ein Abbruch berechtigt war, kann nur der Nutzer beurteilen: "
        "Blocker-Texte durchsehen – Fehlalarme sprechen für eine höhere Schwelle.",
    )


def _gate_finding(t: _Totals) -> Finding:
    total = sum(t.gates.values())
    verdicts = ", ".join(f"{k} {v}" for k, v in sorted(t.gates.items())) or "–"
    facts = [
        f"{total} Gates ({verdicts})",
        f"{t.stop_red}× roter Build beim Session-Ende abgefangen (Stop-Hook)",
    ]
    if total == 0:
        return Finding(
            feature="Phase-Gate",
            verdict="nicht genutzt",
            facts=facts,
            reason="Kein Gate gelaufen (nur in eingerichteten Projekten).",
        )
    if t.stop_red:
        return Finding(
            feature="Phase-Gate",
            verdict="lohnt",
            facts=facts,
            reason="Hat Sessions gestoppt, die sonst mit rotem Build „fertig“ gemeldet hätten.",
        )
    return Finding(
        feature="Phase-Gate",
        verdict="unklar",
        facts=facts,
        reason="Lief, hat aber keinen roten Build am Session-Ende abgefangen.",
    )


def _local_finding(kind: str, label: str, runs: list[tuple[str, int, int]]) -> Finding:
    if not runs:
        return Finding(
            feature=label, verdict="nicht genutzt", facts=["keine Läufe"], reason="Nicht verwendet."
        )
    done = [r for r in runs if r[0] != "blocked"]
    rate = len(done) / len(runs)
    avg_s = sum(r[2] for r in runs) / len(runs) / 1000
    tokens = sum(r[1] for r in done)
    facts = [
        f"{len(runs)} Läufe, {len(done)} erfolgreich ({rate:.0%}), Ø {avg_s:.0f} s",
        f"~{format_tokens(tokens)} Tokens lokal statt in der Cloud",
    ]
    if kind == "review":
        return Finding(
            feature=label,
            verdict="unklar",
            facts=facts,
            reason="Ob die Funde stimmen, misst Heimdall nicht – bisher bekannt: "
            "Fehlalarme bei korrektem Diff.",
        )
    if len(runs) < LOCAL_MIN_RUNS:
        return Finding(
            feature=label,
            verdict="zu wenig Daten",
            facts=facts,
            reason="Unter 3 Läufen ist die Quote Zufall.",
        )
    if rate >= LOCAL_MIN_SUCCESS:
        return Finding(
            feature=label,
            verdict="lohnt",
            facts=facts,
            reason="Mindestens jeder zweite Lauf erfolgreich; Wartezeit gegen gesparte "
            "Tokens selbst abwägen.",
        )
    return Finding(
        feature=label,
        verdict="lohnt nicht",
        facts=facts,
        reason="Weniger als die Hälfte erfolgreich – die Wartezeit ist meist verloren.",
    )


def build_report(
    days: int = 7,
    known_projects: Iterable[Path] = (),
    *,
    loop_threshold: int = 2,
    now: datetime | None = None,
) -> Report:
    if days < 1:
        raise ValueError("Zeitraum muss mindestens 1 Tag sein")
    since = (now or utc_now()) - timedelta(days=days)
    usage = _usage(since)
    totals, used = _collect(project_dbs(known_projects), since, loop_threshold)
    findings = [
        _trim_finding(totals, usage),
        _loop_finding(totals),
        _gate_finding(totals),
        _local_finding("delegate", "Lokale Delegation", totals.local.get("delegate", [])),
        _local_finding("review", "Lokales Review", totals.local.get("review", [])),
        Finding(
            feature="Rollover-Übergaben",
            verdict="nicht genutzt" if not totals.rollovers else "unklar",
            facts=[f"{totals.rollovers} Übergaben erzeugt"],
            reason="Nutzen zeigt sich nur indirekt (kleinerer Kontext in der Folge-Session).",
        ),
    ]
    return Report(since=since, days=days, databases=used, usage=usage, findings=findings)


def format_report(r: Report) -> str:
    u = r.usage
    lines = [
        f"Heimdall-Auswertung – letzte {r.days} Tage",
        f"Verbrauch: {u.sessions} Sessions, {u.messages} Antworten · neu verarbeitet "
        f"{format_tokens(u.fresh)} (Eingabe {format_tokens(u.input)}, Ausgabe "
        f"{format_tokens(u.output)}, Cache-Schreiben {format_tokens(u.cache_write)}) · "
        f"Cache-Lesen {format_tokens(u.cache_read)}",
    ]
    if u.by_project:
        top = list(u.by_project.items())[:5]
        lines.append("Nach Projekt: " + ", ".join(f"{p} {format_tokens(n)}" for p, n in top))
    if u.sessions < MIN_SESSIONS:
        lines.append(f"Hinweis: unter {MIN_SESSIONS} Sessions – Urteile sind vorläufig.")
    for f in r.findings:
        lines += [
            "",
            f"{f.feature}: {f.verdict.upper()}",
            *(f"  · {x}" for x in f.facts),
            f"  → {f.reason}",
        ]
    lines += ["", f"Quellen: {len(r.databases)} Projekt-Datenbanken + gemeinsames Budget"]
    return "\n".join(lines)
