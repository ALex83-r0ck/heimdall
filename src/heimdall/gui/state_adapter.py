"""Zustands-Adapter der GUI: Snapshots und Aktionen ohne jede Qt-Abhängigkeit.

Die Oberfläche zeigt nur fertige Texte aus `DashboardSnapshot` an und ruft Aktionen auf, die
einen Ergebnistext liefern oder ValueError werfen. So ist die gesamte Logik headless testbar.
"""

import re
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from heimdall import contract, doctor, plan, settings, updater
from heimdall.config import HeimdallConfig, find_root, global_dir, is_project, load_config
from heimdall.db import Clock, utc_now
from heimdall.delegate import delegate
from heimdall.desktop import install_desktop
from heimdall.evaluation import build_report, format_report
from heimdall.gate import gate_text
from heimdall.gui import projects
from heimdall.initconfig import Fetch, init_config
from heimdall.installer import install
from heimdall.loopguard import LoopGuard
from heimdall.models import (
    Blocker,
    BudgetLevel,
    ContextStatus,
    RoleStatus,
    RoutingDecision,
    RoutingMode,
    Step,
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
from heimdall.service import format_status, open_session, rollover, run_gate, status
from heimdall.smart import Compressor, Transport, http_post_json
from heimdall.state import LEVEL_LABEL, StateStore, format_tokens, local_label, parse_amount
from heimdall.telemetry import Telemetry, format_stats
from heimdall.transcript import latest_context

NO_PROJECT = "Kein Projekt gewählt – bitte „Projekt wechseln“"
NEEDS_SETUP = (
    "Nur in eingerichteten Projekten – unter Einstellungen „Projekt einrichten“"
    " (legt .heimdall/ und STATE.md an)"
)
MODELS_TTL_S = 10.0  # Modell-Liste nicht bei jedem Takt abfragen


class _Snapshot(BaseModel):
    model_config = ConfigDict(frozen=True)


class Gauge(_Snapshot):
    """Ein Fortschrittsbalken samt Beschriftung."""

    title: str
    percent: float  # 0–100
    level: BudgetLevel
    text: str
    has_limit: bool = True


class DashboardSnapshot(_Snapshot):
    project: str
    managed: bool  # eigenes .heimdall/: Gate, STATE.md, Blocker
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
    steps: list[Step]
    handoff: str  # Pfad der Übergabe-Datei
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
        return f"{format_tokens(used)} genutzt · kein Limit gesetzt (Limits unter Budget)"
    return f"{format_tokens(used)} / {format_tokens(limit)} ({pct or 0:.0%})"


def _percent(pct: float | None) -> float:
    return round(min(1.0, max(0.0, pct or 0.0)) * 100, 1)


def check_project(root: Path) -> Path:
    """Jeder vorhandene Ordner; ohne `.heimdall/` läuft er im globalen Modus."""
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"{root} ist kein Ordner")
    if not is_project(root):
        root = find_root(root)  # Unterordner → Projektwurzel (pyproject.toml/.git)
    if root in (global_dir().resolve(), Path.home().resolve()):
        raise ValueError("Home-Verzeichnis und ~/.heimdall sind keine Projekte")
    return root


class StateAdapter:
    def __init__(
        self,
        root: Path | None,
        *,
        fetch: Fetch | None = None,
        transport: Transport = http_post_json,
        puller: Puller | None = None,
        update_check: Callable[[], updater.UpdateInfo] = updater.check,
        clock: Clock = utc_now,
    ) -> None:
        self._fetch = fetch
        self._transport = transport
        self._puller = puller
        self._update_check = update_check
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

    def _managed(self) -> HeimdallConfig:
        """Gate, Review, Delegation, STATE.md und Blocker nur in eingerichteten Projekten."""
        cfg = self._config()
        if not cfg.managed:
            raise ValueError(NEEDS_SETUP)
        return cfg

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
            managed=cfg.managed,
            taken_at=now,
            five_hour=Gauge(
                title="5-Stunden-Fenster",
                percent=_percent(budget.used_pct),
                level=budget.level,
                text=_usage(budget.window_tokens, budget.budget, budget.used_pct) + relief,
                has_limit=bool(budget.budget),
            ),
            weekly=Gauge(
                title="Woche",
                percent=_percent(week.used_pct),
                level=week.level,
                text=_usage(week.tokens, week.limit, week.used_pct)
                + f" · Reset in {countdown(week.resets_at, now)} ({local_label(week.resets_at)})",
                has_limit=bool(week.limit),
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
            steps=snap.steps,
            handoff=str(cfg.handoff_file),
            tokens_saved_trim=stats.tokens_saved,
            tokens_saved_local=stats.local_tokens,
            loops_caught=stats.loops_detected,
        )

    @staticmethod
    def _context_gauge(context: ContextStatus | None, cfg: HeimdallConfig) -> Gauge:
        if context is None:
            text = "keine Session erfasst (Hooks installiert?)"
            return Gauge(title="Kontext", percent=0, level="green", text=text, has_limit=False)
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

    def gate(self, *, build_only: bool = False) -> str:
        return gate_text(run_gate(self._managed(), "gui", build_only=build_only))

    def review(self) -> str:
        result = review_local(self._managed(), transport=self._transport, fetch=self._fetch)
        return format_review(result)

    def delegate(self, task: str, files: str) -> str:
        """Teilpaket lokal umsetzen; `files` durch Komma oder Semikolon getrennt."""
        names = [name.strip().strip('"') for name in re.split(r"[,;\n]", files) if name.strip()]
        if not names:
            raise ValueError("Mindestens eine Datei angeben, die geändert werden darf")
        if not task.strip():
            raise ValueError("Aufgabe beschreiben")
        result = delegate(
            self._managed(), task, names, transport=self._transport, fetch=self._fetch
        )
        return result.text

    def rollover(self, goal: str = "", next_step: str = "") -> str:
        """Erzeugt handoff.md und liefert den Text für die Zwischenablage."""
        return rollover(self._config(), goal.strip() or None, next_step.strip() or None)

    def pull_models(self, progress: Progress = lambda _: None) -> str:
        cfg = self._config()
        roles = self._roles(cfg, fresh=True)
        if any(r.status == "OFFLINE" for r in roles):
            raise ValueError("Ollama ist nicht erreichbar (`ollama serve`) oder deaktiviert")
        pulled = pull_missing(cfg.ollama, roles, progress, self._puller)
        self._roles(cfg, fresh=True)
        return f"Geladen: {', '.join(pulled)}" if pulled else "Alle Modelle sind vorhanden"

    def recheck_models(self) -> str:
        """Ollama sofort neu fragen (setzt auch die Offline-Pause zurück)."""
        roles = self._roles(self._config(), fresh=True)
        return ", ".join(f"{r.role.removesuffix('_model')}: {r.model} {r.status}" for r in roles)

    def resolve_blocker(self, blocker_id: int) -> str:
        """Blocker abhaken und die zugehörige LoopGuard-Serie zurücksetzen."""
        cfg = self._managed()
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
        cfg = load_config(root)  # ungültige Config vor dem Wechsel melden
        self._root, self._models = root, None
        projects.remember(root)
        mode = "eingerichtet" if cfg.managed else "globaler Modus, nichts wird im Ordner abgelegt"
        return f"Projekt: {root} ({mode})"

    def other_projects(self) -> list[Path]:
        return [path for path in projects.recent() if path != self._root]

    def doctor_and_update(self) -> str:
        """Diagnose plus Update-Prüfung (fragt nur GitHub bzw. `git fetch`)."""
        if self._root is None:
            raise ValueError(NO_PROJECT)
        report = doctor.run(self._root, self._fetch)
        warnings = [f"{f.check}: {f.message}" for f in report.findings if f.level == "WARN"]
        health = "Doctor: alles OK" if report.ok else "Doctor: " + "; ".join(warnings)
        return f"{health}\n{self.check_update().text}"

    def check_update(self) -> updater.UpdateInfo:
        return self._update_check()

    @staticmethod
    def plugin_hint() -> str:
        """Leer, wenn die Plugin-Kopie von Claude Code zur laufenden Version passt."""
        finding = doctor.check_plugin_version()
        return "" if finding.level is doctor.Level.OK else f"{finding.message}. {finding.fix}"

    @staticmethod
    def start_update(info: updater.UpdateInfo) -> str:
        """Startet den Helfer; danach muss sich die GUI beenden, damit er loslegen kann."""
        if not info.available:
            raise ValueError(info.text)
        from heimdall.gui.shortcut import launch_command

        updater.start(info.install, launch_command())
        return "Update läuft – Heimdall startet danach von selbst neu"

    # --- Phase & Zustand ------------------------------------------------------------------

    def _state(self, change: str, action: Callable[[StateStore], object]) -> str:
        with open_session(self._managed()) as s:
            action(s.state)
            s.state.render()
        return change

    def set_phase(self, name: str) -> str:
        if not name.strip():
            raise ValueError("Phasennamen eingeben, z. B. „Phase 9 – GUI“")
        return self._state(f"Phase: {name.strip()}", lambda st: st.set_phase(name.strip()))

    def add_step(self, text: str) -> str:
        if not text.strip():
            raise ValueError("Schritt beschreiben")
        return self._state("Schritt notiert", lambda st: st.add_step(text.strip()))

    def add_blocker(self, text: str) -> str:
        if not text.strip():
            raise ValueError("Blocker beschreiben")
        return self._state("Blocker eingetragen", lambda st: st.add_blocker(text.strip()))

    def reset_loops(self) -> str:
        cfg = self._config()
        with open_session(cfg) as s:
            count = LoopGuard(s.con, cfg.loop_threshold).reset_all()
        return f"LoopGuard zurückgesetzt ({count} Sessions)"

    def confirm_plan(self) -> str:
        path = plan.confirm(self._managed().root)
        return f"{path.name} bestätigt und neu gelockt"

    def stats(self) -> str:
        cfg = self._config()
        with open_session(cfg) as s:
            return format_stats(Telemetry(s.con).stats(cfg.loop_threshold, s.ledger))

    def evaluation(self, days: int = 7) -> str:
        cfg = self._config()
        known = [*projects.recent(), cfg.root]
        return format_report(build_report(days, known, loop_threshold=cfg.loop_threshold))

    def status_text(self) -> str:
        return format_status(status(self._config(), self._fetch))

    # --- Werkzeuge ------------------------------------------------------------------------

    def trim(self, text: str, *, smart: bool = False) -> str:
        if not text.strip():
            raise ValueError("Log einfügen")
        cfg = self._config()
        compress = (
            Compressor.from_config(cfg.trim, cfg.ollama, cfg.circuit_file)
            if smart
            else Compressor.deterministic(cfg.trim)
        )
        result = compress(text).text
        with open_session(cfg) as s:
            Telemetry(s.con).record_trims(compress.results, "gui:trim")
        return result

    def check_handoff(self, text: str) -> str:
        if not text.strip():
            raise ValueError("Rückgabe des Sub-Agents einfügen")
        result = contract.check(text, self._config().budget)
        verdict = "gültig" if result.valid else "verletzt den Vertrag"
        return f"{verdict}\n{result.text}"

    # --- Einrichtung & Einstellungen ------------------------------------------------------

    def setup_project(self, *, rules: bool = False, hooks: bool = False) -> str:
        """Richtet das Projekt ein; Hooks kommen normalerweise vom globalen Plugin."""
        cfg = self._config()
        result = install(cfg, "local", with_claude_md=rules, hooks=hooks)
        parts = [f"Eingerichtet: {cfg.root}", f"STATE.md: {result.state_path}"]
        if result.claude_md_changed:
            parts.append("CLAUDE.md: Heimdall-Regeln ergänzt")
        if result.settings_changed:
            parts.append(f"Hooks: {result.settings_path}")
        return "\n".join(parts)

    def init_config(self, *, global_: bool, auto_model: bool = True) -> str:
        root = self._root if self._root is not None else Path.cwd()
        if not global_:
            self._managed()
        res = init_config(root, auto_model=auto_model, fetch=self._fetch, global_=global_)
        state = "geschrieben" if res.written else "unverändert"
        text = f"{res.path} {state} (Modell: {res.active_model})"
        return text + (f"\n→ {res.hint}" if res.hint else "")

    def install_desktop(self) -> str:
        res = install_desktop(self._config())
        if not res.changed:
            return f"Claude Desktop ist bereits eingerichtet ({res.config_path})"
        return f"Eingetragen in {res.config_path}\n→ Claude Desktop beenden und neu starten"

    def create_shortcut(self) -> str:
        from heimdall.gui.shortcut import create_shortcuts

        return "Verknüpfung angelegt:\n" + "\n".join(create_shortcuts())

    def settings_values(self) -> list[settings.SettingValue]:
        return settings.current(self._root)

    def save_settings(self, scope: settings.Scope, raw: dict[str, str]) -> str:
        """`raw`: Feldtexte je Schlüssel; nur geänderte Felder übergeben, leer = Standard."""
        values = {
            key: settings.parse_value(settings.BY_KEY[key], text) for key, text in raw.items()
        }
        return settings.save(self._root, scope, values).text

    def open_config_hint(self) -> str:
        files = [global_dir() / "config.toml"]
        if self._root is not None and is_project(self._root):
            files.append(self._root / ".heimdall" / "config.toml")
        return "\n".join(f"{p} ({'vorhanden' if p.is_file() else 'fehlt'})" for p in files)
