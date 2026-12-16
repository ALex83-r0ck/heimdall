"""Klickt die echte Kivy-App durch und schreibt je Schritt ein Ergebnis nach JSON.

Aufruf: `python tests/gui_scenario.py <arbeitsordner> <report.json> [screenshot-ordner]`.
Läuft in einem eigenen Prozess (Kivy lässt sich pro Prozess nur einmal starten); unter Linux
braucht es ein Display (`xvfb-run`). `tests/test_gui_app.py` meldet jeden Schritt als Test.
"""

import json
import os
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

STEPS = [
    "start_global_mode",
    "all_pages_render",
    "project_actions_locked",
    "save_limits",
    "calibrate_usage",
    "setup_project",
    "set_phase",
    "blocker_add_and_resolve",
    "note_step",
    "run_gate",
    "switch_routing_mode",
    "trim_log",
    "check_handoff",
    "rollover_with_goal",
    "project_setting",
    "confirm_plan",
    "monitor_view",
    "no_unexpected_errors",
]
CHECK = "import sys; sys.exit('calc ist falsch')"


def _project(root: Path) -> None:
    command = json.dumps([sys.executable, "-B", "-c", CHECK])
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\n\n[tool.heimdall.gate.build_commands]\ncheck = {command}\n',
        encoding="utf-8",
    )
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "init"]):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True
        )


def main() -> int:
    work, report = Path(sys.argv[1]), Path(sys.argv[2])
    shots = Path(sys.argv[3]) if len(sys.argv) > 3 else None
    os.environ["HEIMDALL_HOME"] = str(work / "home")
    os.environ["LOCALAPPDATA"] = str(work / "appdata")
    os.environ["KIVY_NO_ARGS"] = "1"
    os.environ.setdefault("KIVY_LOG_MODE", "PYTHON")
    root = work / "demo"
    root.mkdir(parents=True)
    _project(root)
    before = sorted(p.name for p in root.iterdir())

    from kivy.clock import Clock
    from kivy.core.window import Window

    from heimdall.gui import projects
    from heimdall.gui.app import BlockerRow, Btn, GaugeBase, HeimdallApp, ModeBtn, SettingRow
    from heimdall.gui.state_adapter import StateAdapter

    projects.set_compact(False)
    app = HeimdallApp(StateAdapter(root))
    results: dict[str, dict[str, Any]] = {}

    def screen(name: str) -> Any:
        return app.screen(name)

    def find(widget: Any, kind: type, **attrs: Any) -> Any:
        for child in widget.walk():
            if isinstance(child, kind) and all(getattr(child, k) == v for k, v in attrs.items()):
                return child
        raise AssertionError(f"{kind.__name__} {attrs} nicht gefunden")

    def click(page: str, label: str) -> None:
        app.go(page)
        button = find(screen(page), Btn, label=label)
        assert not button.disabled, f"„{label}“ ist deaktiviert"
        button.dispatch("on_release")

    def confirm_sheet() -> None:
        sheet = app._sheet
        assert sheet is not None, "kein Dialog offen"
        find(sheet, Btn, label=sheet.confirm).dispatch("on_release")

    def rows(page: str, box: str) -> dict[str, Any]:
        container = screen(page).ids[box]
        return {r.key: r for r in container.children if isinstance(r, SettingRow)}

    def log_has(text: str) -> bool:
        return text in app.activity

    # --- Schritte: (Aktion, Prüfung, Zeitlimit) ------------------------------------------
    def start() -> None:
        pass

    def start_ok() -> None:
        assert app.snapshot is not None, "noch kein Snapshot"
        assert not app.managed and app.show_setup, "sollte im globalen Modus starten"
        card = find(screen("overview"), GaugeBase, title="5-Stunden-Fenster")
        assert card.empty and not app.five_hour.has_limit, "Ring ohne Limit sollte leer sein"

    def pages() -> None:
        pass

    def pages_ok() -> None:
        for name in ("overview", "budget", "local", "phase", "tools", "settings"):
            app.page = name
            assert app.full.ids.pages.current == name
        app.page = "overview"

    def locked_ok() -> None:
        assert find(screen("phase"), Btn, label="Gate prüfen").disabled
        assert find(screen("local"), Btn, label="Delegieren").disabled
        assert not find(screen("tools"), Btn, label="Erzeugen und kopieren").disabled

    def limits() -> None:
        found = rows("budget", "budget_settings")
        found["budget.limit_5h"].ids.field.text = "4M"
        found["budget.weekly_token_limit"].ids.field.text = "28M"
        click("budget", "Limits speichern")

    def limits_ok() -> None:
        assert log_has("Gespeichert in"), "kein Speicher-Ergebnis im Protokoll"
        assert app.five_hour is not None and app.five_hour.has_limit
        assert "4.00M" in app.five_hour.text
        text = (work / "home" / "config.toml").read_text(encoding="utf-8")
        assert "limit_5h = 4000000" in text and "# Heimdall" in text
        assert sorted(p.name for p in root.iterdir()) == before, "Ordner wurde verändert"

    def calibrate() -> None:
        screen("budget").ids.used_5h.text = "50%"
        click("budget", "Übernehmen")

    def calibrate_ok() -> None:
        assert app.five_hour.percent == 50, app.five_hour.percent
        assert screen("budget").ids.used_5h.text == "", "Feld sollte geleert sein"

    def setup() -> None:
        app.go("overview")
        find(screen("overview"), Btn, label="Einrichten").dispatch("on_release")
        confirm_sheet()

    def setup_ok() -> None:
        assert app.managed and not app.show_setup
        assert (root / "STATE.md").is_file() and (root / "CLAUDE.md").is_file()
        assert not (root / ".claude").exists(), "Hooks sollten aus bleiben"

    def phase() -> None:
        screen("phase").ids.phase_name.text = "Phase 1 – Demo"
        click("phase", "Phase setzen")

    def phase_ok() -> None:
        assert app.phase == "Phase 1 – Demo", app.phase
        assert "Phase 1 – Demo" in (root / "STATE.md").read_text(encoding="utf-8")

    def blocker() -> None:
        screen("phase").ids.blocker_text.text = "Test bleibt rot"
        click("phase", "Eintragen")

    def blocker_ok() -> None:
        assert app.blocker_count == 1
        row = find(screen("phase"), BlockerRow)
        assert "Test bleibt rot" in row.text
        find(row, Btn, label="Behoben").dispatch("on_release")

    def note() -> None:
        screen("phase").ids.step_text.text = "GUI-Test gelaufen"
        click("phase", "Notieren")

    def note_ok() -> None:
        assert app.blocker_count == 0, "Blocker sollte behoben sein"
        assert "GUI-Test gelaufen" in app.steps_text

    def gate() -> None:
        click("phase", "Gate prüfen")

    def gate_ok() -> None:
        assert "BUILD_FAILED" in app.last_gate, app.last_gate
        assert log_has("calc ist falsch"), "Fehlerausgabe fehlt im Protokoll"

    def mode() -> None:
        app.go("local")
        find(screen("local"), ModeBtn, mode="local_only").dispatch("on_release")

    def mode_ok() -> None:
        assert app.mode == "local_only", app.mode
        assert "Lokal gewählt" in app.routing or "lokal" in app.routing, app.routing

    def trim() -> None:
        lines = [f"zeile {i}" for i in range(300)] + ["Traceback: boom"]
        screen("tools").ids.log_text.text = "\n".join(lines)
        click("tools", "Kürzen und kopieren")

    def trim_ok() -> None:
        assert log_has("Log kürzen") and log_has("boom")

    def handoff() -> None:
        screen("tools").ids.handoff_text.text = "STATUS: done\nFILES: calc.py\nDELTA:\n- ok"
        click("tools", "Prüfen")

    def handoff_ok() -> None:
        assert log_has("gültig")

    def roll() -> None:
        screen("tools").ids.goal.text = "Ziel aus dem GUI-Test"
        click("tools", "Erzeugen und kopieren")

    def roll_ok() -> None:
        handoff_file = root / ".heimdall" / "handoff.md"
        assert "Ziel aus dem GUI-Test" in handoff_file.read_text(encoding="utf-8")

    def project_setting() -> None:
        app.go("settings")
        app.settings_scope = "project"
        found = rows("settings", "all_settings")
        found["gate.min_changed_lines"].ids.field.text = "3"
        click("settings", "Speichern")

    def project_setting_ok() -> None:
        text = (root / ".heimdall" / "config.toml").read_text(encoding="utf-8")
        assert "min_changed_lines = 3" in text
        assert rows("settings", "all_settings")["gate.min_changed_lines"].source.startswith(
            "Projekt"
        )

    def plan() -> None:
        (root / "PLAN.md").write_text("# PLAN\n\n## Ziel\nDemo\n", encoding="utf-8")
        click("phase", "PLAN.md bestätigen")
        confirm_sheet()

    def plan_ok() -> None:
        assert "gelockt" in app.plan_text, app.plan_text

    def monitor() -> None:
        app.set_compact(True)

    def monitor_ok() -> None:
        assert app.root.children[0] is app.mini
        app.set_compact(False)
        assert app.root.children[0] is app.full

    def no_errors_ok() -> None:
        assert "FEHLER" not in app.activity, app.activity[:600]

    plan_steps: list[tuple[Callable[[], None], Callable[[], None], float]] = [
        (start, start_ok, 20),
        (pages, pages_ok, 5),
        (start, locked_ok, 5),
        (limits, limits_ok, 10),
        (calibrate, calibrate_ok, 10),
        (setup, setup_ok, 15),
        (phase, phase_ok, 10),
        (blocker, blocker_ok, 10),
        (note, note_ok, 10),
        (gate, gate_ok, 60),
        (mode, mode_ok, 10),
        (trim, trim_ok, 30),
        (handoff, handoff_ok, 10),
        (roll, roll_ok, 10),
        (project_setting, project_setting_ok, 10),
        (plan, plan_ok, 10),
        (monitor, monitor_ok, 5),
        (start, no_errors_ok, 5),
    ]
    assert len(plan_steps) == len(STEPS)
    state: dict[str, Any] = {"i": 0, "started": 0.0, "acted": False}

    def idle() -> bool:
        return not app.busy and not app._refreshing

    def finish() -> None:
        """Bericht schreiben; optional Screenshots vom Endzustand, je Seite ein Frame später."""
        report.write_text(json.dumps(results, indent=2), encoding="utf-8")
        views = ["overview", "budget", "local", "phase", "tools", "settings", "monitor"]
        if not shots:
            app.stop()
            return

        def show(k: int, _: float = 0) -> None:
            if k == len(views):
                app.stop()
                return
            if views[k] == "monitor":
                app.set_compact(True)
            else:
                app.page = views[k]
            Clock.schedule_once(lambda _: shoot(k), 0.6)

        def shoot(k: int) -> None:
            Window.screenshot(name=str(shots / f"{k + 1}_{views[k]}.png"))
            show(k + 1)

        app.show_log = True
        show(0)

    def tick(_: float) -> None:
        i = state["i"]
        if i >= len(plan_steps):
            if i == len(plan_steps):
                state["i"] = i + 1
                finish()
            return
        act, check, limit = plan_steps[i]
        now = time.monotonic()
        if not state["acted"]:
            if not idle():
                return
            state["started"], state["acted"] = now, True
            try:
                act()
            except Exception:
                results[STEPS[i]] = {"ok": False, "error": traceback.format_exc(limit=3)}
                state["i"], state["acted"] = i + 1, False
            return
        if now - state["started"] < 0.4 or not idle():
            return
        try:
            check()
        except Exception:
            if now - state["started"] < limit:
                return  # Hintergrund-Thread noch nicht fertig: erneut prüfen
            results[STEPS[i]] = {"ok": False, "error": traceback.format_exc(limit=3)}
        else:
            results[STEPS[i]] = {"ok": True, "seconds": round(now - state["started"], 2)}
        state["i"], state["acted"] = i + 1, False

    Clock.schedule_once(lambda _: Clock.schedule_interval(tick, 0.1), 1.0)
    app.run()
    if not report.exists():
        report.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
