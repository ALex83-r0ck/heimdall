"""Cache- & Context-Wächter und State-Rollover (`.heimdall/handoff.md`)."""

import re
import sys
from datetime import datetime
from pathlib import Path

import duckdb

from heimdall.config import CacheConfig, HeimdallConfig
from heimdall.gate import Runner, run_command
from heimdall.models import ContextStatus, LastGate, SessionContext
from heimdall.state import BEGIN, END, StateStore, budget_lines


def evaluate(ctx: SessionContext, now: datetime, cfg: CacheConfig) -> ContextStatus:
    """Kritisch: Kontext > Hard-Limit, oder Kontext > Soft-Limit UND Cache kalt."""
    idle = int((now - ctx.last_assistant_ts).total_seconds()) if ctx.last_assistant_ts else None
    cold = idle is not None and idle > cfg.ttl_s
    tokens = ctx.context_tokens
    if tokens > cfg.context_hard_tokens:
        reason = f"Kontext ~{tokens // 1000}k > Hard-Limit {cfg.context_hard_tokens // 1000}k"
        rollover = True
    elif tokens > cfg.context_soft_tokens and cold:
        reason = (
            f"Kontext ~{tokens // 1000}k > {cfg.context_soft_tokens // 1000}k und Cache kalt "
            f"(idle {idle // 60 if idle else 0} min > TTL {cfg.ttl_s // 60} min)"
        )
        rollover = True
    else:
        reason = f"Kontext ~{tokens // 1000}k, " + ("Cache kalt" if cold else "Cache warm")
        rollover = False
    return ContextStatus(
        session=ctx.session,
        context_tokens=tokens,
        idle_s=idle,
        cache_cold=cold,
        rollover=rollover,
        reason=reason,
    )


def rollover_advice(status: ContextStatus, cfg: HeimdallConfig | None = None) -> str:
    command, target = "uv run heimdall rollover", ".heimdall/handoff.md"
    if cfg is not None and not cfg.managed:
        # Ohne Einrichtung gibt es im Projekt kein `heimdall`: genau diese Installation aufrufen.
        python, root = Path(sys.executable).as_posix(), cfg.root.resolve().as_posix()
        command = f'"{python}" -m heimdall --root "{root}" rollover'
        target = cfg.handoff_file.as_posix()
    return (
        f"Heimdall: Rollover empfohlen – {status.reason}. "
        f"`{command}` ausführen und neue Session mit „Lies {target}“ starten."
    )


# --- Handoff ---------------------------------------------------------------


def _manual_part(state_text: str) -> str:
    start, end = state_text.find(BEGIN), state_text.find(END)
    if start != -1 and end > start:
        return state_text[:start] + state_text[end + len(END) :]
    return state_text


def section(state_text: str, heading: str) -> list[str]:
    """Nicht-leere Zeilen unter `## <heading>` bis zur nächsten `## `-Überschrift."""
    match = re.search(rf"^##\s+{re.escape(heading)}\s*$", state_text, re.MULTILINE)
    if not match:
        return []
    rest = state_text[match.end() :]
    stop = re.search(r"^##\s", rest, re.MULTILINE)
    body = rest[: stop.start()] if stop else rest
    return [line.strip() for line in body.splitlines() if line.strip()]


def current_phase(state_path: Path, recorded: str | None) -> str:
    """Phase aus dem manuellen Teil von STATE.md, sonst die per `state phase` gesetzte."""
    text = state_path.read_text(encoding="utf-8") if state_path.exists() else ""
    return " ".join(section(_manual_part(text), "Aktuelle Phase")) or recorded or ""


def last_gate(con: duckdb.DuckDBPyConnection) -> LastGate | None:
    row = con.execute(
        "SELECT verdict, changed_lines, ts FROM gate_events ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return LastGate(verdict=row[0], changed_lines=row[1], ts=row[2]) if row else None


def changed_files(root: Path, runner: Runner = run_command) -> list[str]:
    """`git status --porcelain` funktioniert auch ohne ersten Commit."""
    proc = runner(["git", "status", "--porcelain", "--untracked-files=all"], root)
    if proc.returncode != 0:
        return []
    return [line[3:].strip() for line in proc.stdout.splitlines() if len(line) > 3]


def _bullets(items: list[str], limit: int, width: int = 160) -> list[str]:
    shown = [f"- {i.lstrip('- ')[:width]}" for i in items[-limit:]] if limit else []
    hidden = len(items) - len(shown)
    return shown + ([f"- … (+{hidden} weitere)"] if hidden > 0 else []) or ["- keine"]


def build_handoff(
    *,
    goal: str,
    done: list[str],
    files: list[str],
    blockers: list[str],
    last_gate: str | None,
    budget: list[str],
    next_step: str,
    max_chars: int,
) -> str:
    """Deterministisch: Listen schrumpfen, bis das Zeichenlimit passt; danach harter Schnitt."""
    limits = [8, 15, 5]
    while True:
        parts = [
            "# Heimdall Handoff",
            "Neue Session: diese Datei zuerst lesen; Details nur bei Bedarf nachladen.",
            "",
            f"## Ziel / Phase\n{goal[:300] or '–'}",
            "",
            "## Abgeschlossen",
            *_bullets(done, limits[0]),
            "",
            "## Geänderte Dateien (uncommitted)",
            *_bullets(files, limits[1], 120),
            "",
            "## Offene Blocker",
            *_bullets(blockers, limits[2]),
            "",
            f"## Letztes Gate\n{last_gate or '–'}",
            "",
            "## Budget",
            *budget[:3],
            "",
            f"## Nächster Schritt\n{next_step[:400] or '–'}",
        ]
        text = "\n".join(parts) + "\n"
        if len(text) <= max_chars or not any(limits):
            break
        biggest = max(range(3), key=lambda i: limits[i])
        limits[biggest] -= 1
    if len(text) > max_chars:
        text = text[: max_chars - 14].rstrip() + "\n…[gekürzt]\n"
    return text


def write_handoff(
    con: duckdb.DuckDBPyConnection,
    state: StateStore,
    state_path: Path,
    handoff_path: Path,
    root: Path,
    cfg: CacheConfig,
    goal: str | None = None,
    next_step: str | None = None,
    runner: Runner = run_command,
) -> str:
    text = state_path.read_text(encoding="utf-8") if state_path.exists() else ""
    manual = _manual_part(text)
    snap = state.snapshot(step_limit=8)
    last = last_gate(con)
    gate = (
        f"{last.verdict} (changed_lines={last.changed_lines}, {last.ts:%Y-%m-%d %H:%M} UTC)"
        if last
        else None
    )
    handoff = build_handoff(
        goal=goal or current_phase(state_path, snap.phase),
        done=section(manual, "Abgeschlossen")[-5:] + [s.text for s in snap.steps],
        files=changed_files(root, runner),
        blockers=[f"#{b.id} {b.text}" for b in snap.blockers],
        last_gate=gate,
        budget=budget_lines(snap.budget),
        next_step=next_step or " ".join(section(manual, "Nächster Schritt")),
        max_chars=cfg.handoff_max_chars,
    )
    handoff_path.parent.mkdir(parents=True, exist_ok=True)
    handoff_path.write_text(handoff, encoding="utf-8")
    state.add_step(f"Rollover → {handoff_path.name} ({len(handoff)} Zeichen)")
    state.render()
    return handoff
