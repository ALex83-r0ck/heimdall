"""Gemeinsame Anwendungsschicht für CLI, MCP-Server und GUI.

Jede Funktion öffnet die DuckDB nur kurz: Gate- und Modell-Läufe halten nie den Datei-Lock,
damit parallele Hooks, MCP-Server und GUI sich nicht gegenseitig blockieren.
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import NamedTuple

import duckdb

from heimdall import plan
from heimdall.budgetdb import open_ledger
from heimdall.config import HeimdallConfig
from heimdall.db import connect
from heimdall.gate import Runner, build_gate, phase_gate, run_command
from heimdall.initconfig import Fetch
from heimdall.models import GateResult, StatusReport
from heimdall.rollover import current_phase, last_gate, write_handoff
from heimdall.routing import decide, get_mode, installed_models, role_status
from heimdall.smart import Compressor
from heimdall.state import LEVEL_LABEL, BudgetLedger, StateStore, budget_lines
from heimdall.telemetry import Telemetry


class Session(NamedTuple):
    con: duckdb.DuckDBPyConnection  # Projekt: LoopGuard, Telemetrie, State
    ledger: BudgetLedger  # global, öffnet erst bei Bedarf
    state: StateStore


_DB_LOCK = threading.RLock()  # GUI: Aktualisierung und Aktionen laufen in mehreren Threads


@contextmanager
def open_session(cfg: HeimdallConfig) -> Iterator[Session]:
    with _DB_LOCK:
        con = connect(cfg.db_file)
        ledger = open_ledger(cfg, con)
        try:
            state = StateStore(con, cfg.state_path, ledger, managed=cfg.managed)
            yield Session(con, ledger, state)
        finally:
            ledger.close()
            con.close()


def run_gate(
    cfg: HeimdallConfig,
    origin: str,
    *,
    build_only: bool = False,
    runner: Runner = run_command,
) -> GateResult:
    """Gate ausführen (ohne offene DB), danach Ergebnis und Log-Verdichtung verbuchen."""
    compress = Compressor.from_config(cfg.trim, cfg.ollama, cfg.circuit_file)
    if build_only:
        result = build_gate(cfg.gate, cfg.trim, cfg.root, runner, compress)
    else:
        result = phase_gate(cfg.gate, cfg.trim, cfg.root, runner, compress=compress)
    with open_session(cfg) as s:
        telemetry = Telemetry(s.con)
        telemetry.record_trims(compress.results, origin)
        telemetry.record_gate(result, origin)
    return result


def rollover(cfg: HeimdallConfig, goal: str | None = None, next_step: str | None = None) -> str:
    with open_session(cfg) as s:
        return write_handoff(
            s.con,
            s.state,
            cfg.state_path,
            cfg.handoff_file,
            cfg.root,
            cfg.cache,
            goal=goal,
            next_step=next_step,
        )


def status(cfg: HeimdallConfig, fetch: Fetch | None = None) -> StatusReport:
    with open_session(cfg) as s:
        snap = s.state.snapshot()
        mode = get_mode(s.con)
        gate = last_gate(s.con)
    roles = role_status(cfg.ollama, installed_models(cfg.ollama, fetch, cfg.circuit_file))
    text = plan.read(cfg.root)
    return StatusReport(
        project=str(cfg.root),
        phase=current_phase(cfg.state_path, snap.phase),
        plan=plan.lock_state(text),
        stack=plan.stack(text),
        budget=snap.budget,
        routing=decide(mode, snap.budget.effective_status, roles),
        roles=roles,
        blockers=snap.blockers,
        last_gate=gate,
    )


def format_status(r: StatusReport) -> str:
    roles = ", ".join(f"{x.role.removesuffix('_model')}={x.model} {x.status}" for x in r.roles)
    gate = f"{r.last_gate.verdict} ({r.last_gate.ts:%Y-%m-%d %H:%M} UTC)" if r.last_gate else "–"
    lines = [
        f"Projekt: {r.project}",
        f"Phase: {r.phase or '–'} (PLAN.md: {r.plan})",
        f"Ampel gesamt: {LEVEL_LABEL[r.budget.effective_status]}",
        *budget_lines(r.budget),
        f"Routing: {r.routing.mode} → {r.routing.target} ({r.routing.reason})",
        f"Ollama: {roles}",
        f"Letztes Gate: {gate}",
        "Offene Blocker:",
        *([f"- #{b.id} {b.text}" for b in r.blockers] or ["- keine"]),
    ]
    return "\n".join(lines)
