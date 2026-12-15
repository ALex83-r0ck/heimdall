"""Zustands-Adapter der GUI: Snapshots und Aktionen ohne jede Kivy-Abhängigkeit.

Die Oberfläche zeigt nur fertige Texte aus `DashboardSnapshot` an und ruft Aktionen auf, die
einen Ergebnistext liefern oder ValueError werfen. So ist die gesamte Logik headless testbar.
"""

import re
import time
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from heimdall import __version__, doctor, plan
from heimdall.config import HeimdallConfig, is_project, load_config
from heimdall.db import Clock, utc_now
from heimdall.delegate import delegate
from heimdall.gate import gate_text
from heimdall.gui import projects
from heimdall.initconfig import Fetch
from heimdall.loopguard import LoopGuard
from heimdall.models import (
    Blocker,
    BudgetLevel,
    ContextStatus,
    RoleStatus,
    RoutingDecision,
    RoutingMode,
)
from heimdall.review import format_review, review_local
from heimdall.rollover import current_phase, evaluate, last_gate
from heimdall.routing import (
    Progress,
    Puller,
    decide,
    get_mode,
    installed_models,
    pull_missing,
    role_status,
    set_mode,
)
from heimdall.service import open_session, rollover, run_gate
from heimdall.smart import Transport, http_post_json
from heimdall.state import LEVEL_LABEL, format_tokens, local_label, parse_amount
from heimdall.telemetry import Telemetry
from heimdall.transcript import latest_context
from heimdall.updates import update_status

NO_PROJECT = "Kein Projekt gewählt – bitte „Projekt wechseln“"
MODELS_TTL_S = 10.0  # Modell-Liste nicht bei jedem Takt abfragen


class _Snapshot(BaseModel):
    model_config = ConfigDict(frozen=True)


class Gauge(_Snapshot):
    """Ein Fortschrittsbalken samt Beschriftung."""

    title: str
    percent: float  # 0–100
    level: BudgetLevel
    text: str


class DashboardSnapshot(_Snapshot):
    project: str
    taken_at: datetime
    # Panel 1 – Budget
    five_hour: Gauge
    weekly: Gauge
    effective_status: BudgetLevel
    burn_rate: str
    agents: str
    max_agents: int
    hours: list[int]  # gewichtete Tokens je Stunde, älteste zuerst
    context: Gauge
    rollover_advised: bool
    # Panel 2 – Routing
    routing_mode: RoutingMode
    routing: RoutingDecision
    roles: list[RoleStatus]
    cooldown_s: int
    # Panel 3 – Phase & Gate
    phase: str
    plan_state: str
    stack: list[str]
    last_gate: str
    blockers: list[Blocker]
    # Panel 4 – Bilanz
    tokens_saved_trim: int
    tokens_saved_local: int
    loops_caught: int

    @property
    def can_pull(self) -> bool:
        return any(r.status == "MISSING" for r in self.roles)


def countdown(target: datetime, now: datetime) -> str:
    minutes = max(0, int((target - now).total_seconds())) // 60
    days, hours = minutes // 1440, minutes % 1440 // 60
    if days:
        return f"{days} T {hours} h"
    return f"{hours} h {minutes % 60} min" if hours else f"{minutes} min"


def _usage(used: int, limit: int | None, pct: float | None) -> str:
    if not limit:
        return f"{format_tokens(used)} genutzt, kein Limit gesetzt"
    return f"{format_tokens(used)} / {format_tokens(limit)} ({pct or 0:.0%})"


def _percent(pct: float | None) -> float:
    return round(min(1.0, max(0.0, pct or 0.0)) * 100, 1)


def check_project(root: Path) -> Path:
    root = root.expanduser().resolve()
    if not is_project(root):
        raise ValueError(f"{root} ist kein Heimdall-Projekt (dort zuerst `heimdall install`)")
    return root


class StateAdapter:
    def __init__(
        self,
        root: Path | None,
        *,
        fetch: Fetch | None = None,
        transport: Transport = http_post_json,
        puller: Puller | None = None,
        releases: Fetch | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self._fetch = fetch
        self._transport = transport
        self._puller = puller
        self._releases = releases
        self._clock = clock
        self._models: tuple[float, set[str] | None] | None = None
        self._root = check_project(root) if root is not None else None

    @property
    def root(self) -> Path | None:
        return self._root

    def _config(self) -> HeimdallConfig:
        if self._root is None:
            raise ValueError(NO_PROJECT)
        return load_config(self._root)  # je Zugriff neu: Config-Änderungen wirken sofort

    def _roles(self, cfg: HeimdallConfig, *, fresh: bool = False) -> list[RoleStatus]:
        now = time.monotonic()
        if fresh or self._models is None or now - self._models[0] > MODELS_TTL_S:
            circuit = None if fresh else cfg.circuit_file
            self._models = (now, installed_models(cfg.ollama, self._fetch, circuit))
            if fresh and self._models[1] is not None:
                cfg.circuit_file.unlink(missing_ok=True)  # wieder erreichbar
        return role_status(cfg.ollama, self._models[1])

    # --- Lesen ----------------------------------------------------------------------------

    def snapshot(self) -> DashboardSnapshot:
        cfg = self._config()
        now = self._clock()
        with open_session(cfg) as s:
            snap = s.state.snapshot()
            mode = get_mode(s.con)
            gate = last_gate(s.con)
            stats = Telemetry(s.con).stats(cfg.loop_threshold, s.ledger)
            session = latest_context(s.ledger.con, cfg.slug)
        context = evaluate(session, now, cfg.cache) if session else None
        budget, week = snap.budget, snap.budget.weekly
        assert week is not None  # der Ledger liefert das Wochenfenster immer
        roles = self._roles(cfg)
        relief = (
            f" · erste Entlastung in {countdown(budget.relief_at, now)}" if budget.relief_at else ""
        )
        pace = f" (Pace {format_tokens(budget.hourly_pace)}/h)" if budget.hourly_pace else ""
        agents = budget.max_parallel_agents
        text = plan.read(cfg.root)
        return DashboardSnapshot(
            project=str(cfg.root),
            taken_at=now,
            five_hour=Gauge(
                title="5-Stunden-Fenster",
                percent=_percent(budget.used_pct),
                level=budget.level,
                text=_usage(budget.window_tokens, budget.budget, budget.used_pct) + relief,
            ),
            weekly=Gauge(
                title="Woche",
                percent=_percent(week.used_pct),
                level=week.level,
                text=_usage(week.tokens, week.limit, week.used_pct)
                + f" · Reset in {countdown(week.resets_at, now)} ({local_label(week.resets_at)})",
            ),
            effective_status=budget.effective_status,
            burn_rate=f"Burn-Rate {format_tokens(budget.hour_tokens)}/h{pace}",
            agents=f"max_parallel_agents = {agents}" + (" (pausieren)" if agents == 0 else ""),
            max_agents=agents,
            hours=budget.slices,
            context=self._context_gauge(context, cfg),
            rollover_advised=context is not None and context.rollover,
            routing_mode=mode,
            routing=decide(mode, budget.effective_status, roles),
            roles=roles,
            cooldown_s=self._cooldown(cfg),
            phase=current_phase(cfg.state_path, snap.phase) or "–",
            plan_state=plan.lock_state(text),
            stack=plan.stack(text),
            last_gate=(
                f"{gate.verdict} · {local_label(gate.ts)}" if gate else "noch kein Gate gelaufen"
            ),
            blockers=snap.blockers,
            tokens_saved_trim=stats.tokens_saved,
            tokens_saved_local=stats.local_tokens,
            loops_caught=stats.loops_detected,
        )

    @staticmethod
    def _context_gauge(context: ContextStatus | None, cfg: HeimdallConfig) -> Gauge:
        if context is None:
            text = "keine Session erfasst (Hooks installiert?)"
            return Gauge(title="Kontext", percent=0, level="green", text=text)
        tokens = context.context_tokens
        level: BudgetLevel = "green"
        if context.rollover:
            level = "red"
        elif tokens > cfg.cache.context_soft_tokens:
            level = "yellow"
        return Gauge(
            title="Kontext der letzten Session",
            percent=_percent(tokens / cfg.cache.context_hard_tokens),
            level=level,
            text=context.reason,
        )

    @staticmethod
    def _cooldown(cfg: HeimdallConfig) -> int:
        try:
            age = time.time() - cfg.circuit_file.stat().st_mtime
        except OSError:
            return 0
        return max(0, round(cfg.ollama.offline_cooldown_s - age))

    # --- Aktionen -------------------------------------------------------------------------

    def set_budget(self, used_5h: str = "", used_weekly: str = "") -> str:
        if not used_5h.strip() and not used_weekly.strip():
            raise ValueError("Mindestens einen Wert eingeben (z. B. 45% oder 1.2M)")
        with open_session(self._config()) as s:
            five = parse_amount(used_5h, s.ledger.limit("5h")) if used_5h.strip() else None
            week = (
                parse_amount(used_weekly, s.ledger.limit("weekly")) if used_weekly.strip() else None
            )
            if five is not None:
                s.ledger.calibrate("5h", five)
            if week is not None:
                s.ledger.calibrate("weekly", week)
            s.state.render()
            return f"Kalibriert – Ampel {LEVEL_LABEL[s.ledger.status().effective_status]}"

    def clear_budget(self) -> str:
        with open_session(self._config()) as s:
            s.ledger.clear_calibration()
            s.state.render()
        return "Kalibrierung entfernt"

    def set_mode(self, mode: str) -> str:
        with open_session(self._config()) as s:
            return f"Routing-Modus: {set_mode(s.con, mode)}"

    def gate(self) -> str:
        return gate_text(run_gate(self._config(), "gui"))

    def review(self) -> str:
        result = review_local(self._config(), transport=self._transport, fetch=self._fetch)
        return format_review(result)

    def delegate(self, task: str, files: str) -> str:
        """Teilpaket lokal umsetzen; `files` durch Komma oder Semikolon getrennt."""
        names = [name.strip().strip('"') for name in re.split(r"[,;\n]", files) if name.strip()]
        if not names:
            raise ValueError("Mindestens eine Datei angeben, die geändert werden darf")
        result = delegate(self._config(), task, names, transport=self._transport, fetch=self._fetch)
        return result.text

    def rollover(self) -> str:
        """Erzeugt handoff.md und liefert den Text für die Zwischenablage."""
        return rollover(self._config())

    def pull_models(self, progress: Progress = lambda _: None) -> str:
        cfg = self._config()
        roles = self._roles(cfg, fresh=True)
        if any(r.status == "OFFLINE" for r in roles):
            raise ValueError("Ollama ist nicht erreichbar (`ollama serve`) oder deaktiviert")
        pulled = pull_missing(cfg.ollama, roles, progress, self._puller)
        self._roles(cfg, fresh=True)
        return f"Geladen: {', '.join(pulled)}" if pulled else "Alle Modelle sind vorhanden"

    def resolve_blocker(self, blocker_id: int) -> str:
        """Blocker abhaken und die zugehörige LoopGuard-Serie zurücksetzen."""
        cfg = self._config()
        with open_session(cfg) as s:
            session = s.state.blocker_session(blocker_id)
            if not s.state.resolve_blocker(blocker_id):
                raise ValueError(f"Kein offener Blocker #{blocker_id}")
            if session is not None:
                LoopGuard(s.con, cfg.loop_threshold).progress(session)
            s.state.render()
        return f"Blocker #{blocker_id} behoben"

    def switch_project(self, path: str) -> str:
        if not path.strip():
            raise ValueError("Projektpfad eingeben")
        root = check_project(Path(path.strip().strip('"')))
        load_config(root)  # ungültige Config vor dem Wechsel melden
        self._root, self._models = root, None
        projects.remember(root)
        return f"Projekt: {root}"

    def other_projects(self) -> list[Path]:
        return [path for path in projects.recent() if path != self._root]

    def doctor_and_update(self) -> str:
        """Fragt GitHub nach der neuesten Version; nur auf Klick, nie automatisch."""
        if self._root is None:
            raise ValueError(NO_PROJECT)
        report = doctor.run(self._root, self._fetch)
        warnings = [f"{f.check}: {f.message}" for f in report.findings if f.level == "WARN"]
        health = "Doctor: alles OK" if report.ok else "Doctor: " + "; ".join(warnings)
        return f"{health}\n{update_status(__version__, self._releases)}"
