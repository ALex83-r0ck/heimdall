"""Die echte Qt-App wird per Klick durchgespielt, jeder Schritt ist ein Test.

Läuft im selben Prozess mit `QT_QPA_PLATFORM=offscreen` (kein Display nötig). Die Schritte bauen
aufeinander auf, deshalb spielt eine Modul-Fixture das ganze Szenario einmal durch und jeder Test
prüft sein Ergebnis. Screenshots: `HEIMDALL_GUI_SHOTS=<ordner> uv run pytest tests/test_gui_app.py`.
"""

import json
import os
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from heimdall import gui

pytestmark = pytest.mark.gui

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
    "update_offer",
    "no_unexpected_errors",
]
PAGES = ("overview", "budget", "local", "phase", "tools", "activity", "settings")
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


def _scenario(work: Path, shots: Path | None) -> dict[str, dict[str, Any]]:  # noqa: C901, PLR0915
    from PySide6.QtWidgets import QApplication

    from heimdall.gui import projects
    from heimdall.gui.app import HeimdallWindow, create_app
    from heimdall.gui.state_adapter import DashboardSnapshot, StateAdapter

    root = work / "demo"
    root.mkdir(parents=True)
    _project(root)
    before = sorted(p.name for p in root.iterdir())
    projects.set_compact(False)
    create_app()
    from heimdall import updater

    offer = updater.UpdateInfo(
        updater.Install("tool", work), "1.4.0", "9.9.9", 0, True, "Heimdall 1.4.0: 9.9.9 da"
    )
    win = HeimdallWindow(StateAdapter(root, update_check=lambda: offer), tray=False)
    win.show()

    def pump(seconds: float = 0.05) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            QApplication.processEvents()
            time.sleep(0.01)

    def settle(limit: float) -> None:
        """Wartet, bis Aktion und Auffrischung durch sind."""
        end = time.monotonic() + limit
        while time.monotonic() < end:
            pump()
            if not win.busy and win.runner.pending == 0:
                return
        raise AssertionError(f"nach {limit} s noch beschäftigt ({win.busy or 'Auffrischung'})")

    def click(page: str, label: str) -> None:
        win.go(page)
        settle(10)
        button = win.buttons[f"{page}:{label}"]
        assert button.isEnabled(), f"„{label}“ ist deaktiviert"
        button.click()

    def confirm_dialog() -> None:
        assert win.dialog is not None and win.dialog.isVisible(), "kein Dialog offen"
        dialog = win.dialog
        dialog.yesButton.click()
        end = time.monotonic() + 5  # der Dialog blendet erst aus, dann kommt `accepted`
        while dialog.isVisible() and time.monotonic() < end:
            pump()
        pump(0.1)

    def rows(group: str) -> dict[str, Any]:
        return {row.key: row for row in win.setting_rows[group]}

    def log_has(text: str) -> bool:
        return text in "".join(win.activity)

    def snap() -> DashboardSnapshot:
        assert win.snapshot is not None, "noch kein Snapshot"
        return win.snapshot

    # --- Schritte: (Aktion, Prüfung, Zeitlimit) ----------------------------------------------

    def nothing() -> None:
        pass

    def start_ok() -> None:
        assert not snap().managed and win.banner.isVisible(), "sollte im globalen Modus starten"
        card = win.gauges["five_hour"]
        assert card.empty and card.ring.format() == "–", "Ring ohne Limit sollte leer sein"

    def pages_ok() -> None:
        for name in PAGES:
            win.go(name)
            pump()
            assert win.page == name, win.page
        win.go("overview")

    def locked_ok() -> None:
        assert not win.buttons["phase:Gate prüfen"].isEnabled()
        assert not win.buttons["local:Delegieren"].isEnabled()
        assert win.buttons["tools:Erzeugen und kopieren"].isEnabled()

    def limits() -> None:
        win.go("budget")
        settle(10)
        found = rows("Budget")
        found["budget.limit_5h"].field.setText("4M")
        found["budget.weekly_token_limit"].field.setText("28M")
        click("budget", "Limits speichern")

    def limits_ok() -> None:
        assert log_has("Gespeichert in"), "kein Speicher-Ergebnis im Protokoll"
        assert snap().five_hour.has_limit and "4.00M" in snap().five_hour.text
        assert not win.gauges["five_hour"].empty
        text = (work / "home" / "config.toml").read_text(encoding="utf-8")
        assert "limit_5h = 4000000" in text and "# Heimdall" in text
        assert sorted(p.name for p in root.iterdir()) == before, "Ordner wurde verändert"

    def calibrate() -> None:
        win.used_5h.setText("50%")
        click("budget", "Übernehmen")

    def calibrate_ok() -> None:
        assert snap().five_hour.percent == 50, snap().five_hour.percent
        assert win.used_5h.text() == "", "Feld sollte geleert sein"

    def setup() -> None:
        click("overview", "Einrichten")
        confirm_dialog()

    def setup_ok() -> None:
        assert snap().managed and not win.banner.isVisible()
        assert (root / "STATE.md").is_file() and (root / "CLAUDE.md").is_file()
        assert not (root / ".claude").exists(), "Hooks sollten aus bleiben"
        assert win.buttons["phase:Gate prüfen"].isEnabled()

    def phase() -> None:
        win.phase_name.setText("Phase 1 – Demo")
        click("phase", "Phase setzen")

    def phase_ok() -> None:
        assert snap().phase == "Phase 1 – Demo", snap().phase
        assert win.phase_labels[1].text() == "Phase 1 – Demo"
        assert "Phase 1 – Demo" in (root / "STATE.md").read_text(encoding="utf-8")

    def blocker() -> None:
        win.blocker_text.setText("Test bleibt rot")
        click("phase", "Eintragen")

    def blocker_ok() -> None:
        assert len(snap().blockers) == 1 and len(win.blocker_rows) == 1
        assert "Test bleibt rot" in snap().blockers[0].text
        win.blocker_rows[0][1].click()  # „Behoben“, geprüft im nächsten Schritt

    def note() -> None:
        settle(10)
        win.step_text.setText("GUI-Test gelaufen")
        click("phase", "Notieren")

    def note_ok() -> None:
        assert not snap().blockers, "Blocker sollte behoben sein"
        assert "GUI-Test gelaufen" in win.steps_label.text()

    def gate() -> None:
        click("phase", "Gate prüfen")

    def gate_ok() -> None:
        assert "BUILD_FAILED" in snap().last_gate, snap().last_gate
        assert log_has("calc ist falsch"), "Fehlerausgabe fehlt im Protokoll"

    def mode() -> None:
        win.go("local")
        win.buttons["local:modes"].widget("local_only").click()

    def mode_ok() -> None:
        assert snap().routing_mode == "local_only", snap().routing_mode
        assert win.buttons["overview:modes"].currentRouteKey() == "local_only"
        assert "okal" in win.routing_labels[0].text(), win.routing_labels[0].text()

    def trim() -> None:
        lines = [f"zeile {i}" for i in range(300)] + ["Traceback: boom"]
        win.log_text.setPlainText("\n".join(lines))
        click("tools", "Kürzen und kopieren")

    def trim_ok() -> None:
        assert log_has("Log kürzen") and log_has("boom")
        assert "boom" in QApplication.clipboard().text()

    def handoff() -> None:
        win.handoff_text.setPlainText("STATUS: done\nFILES: calc.py\nDELTA:\n- ok")
        click("tools", "Prüfen")

    def handoff_ok() -> None:
        assert log_has("gültig")

    def roll() -> None:
        win.goal.setText("Ziel aus dem GUI-Test")
        click("tools", "Erzeugen und kopieren")

    def roll_ok() -> None:
        handoff_file = root / ".heimdall" / "handoff.md"
        assert "Ziel aus dem GUI-Test" in handoff_file.read_text(encoding="utf-8")

    def project_setting() -> None:
        win.go("settings")
        settle(10)
        win.scope_switch.widget("project").click()
        rows("")["gate.min_changed_lines"].field.setText("3")
        click("settings", "Speichern")

    def project_setting_ok() -> None:
        assert win.settings_scope == "project"
        text = (root / ".heimdall" / "config.toml").read_text(encoding="utf-8")
        assert "min_changed_lines = 3" in text
        assert rows("")["gate.min_changed_lines"].source.startswith("Projekt")

    def plan() -> None:
        (root / "PLAN.md").write_text("# PLAN\n\n## Ziel\nDemo\n", encoding="utf-8")
        click("phase", "PLAN.md bestätigen")
        confirm_dialog()

    def plan_ok() -> None:
        assert "gelockt" in snap().plan_state, snap().plan_state

    def monitor() -> None:
        win.set_compact(True)

    def monitor_ok() -> None:
        assert win.monitor.isVisible() and not win.isVisible()
        assert win.monitor.phase.text() == "Phase 1 – Demo"
        if shots:
            win.monitor.grab().save(str(shots / "monitor.png"))
        win.set_compact(False)
        assert win.isVisible() and not win.monitor.isVisible()

    def update() -> None:
        assert not win.update_button.isEnabled()
        click("settings", "Nach Updates suchen")

    def update_ok() -> None:
        assert win.update_button.isEnabled() and win.update_bar is not None
        assert win.update_label.text() == "Heimdall 1.4.0: 9.9.9 da"
        win.update_button.click()  # nur der Rückfrage-Dialog, kein echtes Update
        assert win.dialog is not None and win.dialog.isVisible()
        win.dialog.cancelButton.click()
        pump(0.3)

    def no_errors_ok() -> None:
        assert ">FEHLER<" not in "".join(win.activity), win.activity[:3]

    plan_steps: list[tuple[Callable[[], None], Callable[[], None], float]] = [
        (nothing, start_ok, 20),
        (nothing, pages_ok, 5),
        (nothing, locked_ok, 5),
        (limits, limits_ok, 10),
        (calibrate, calibrate_ok, 10),
        (setup, setup_ok, 15),
        (phase, phase_ok, 10),
        (blocker, blocker_ok, 10),
        (note, note_ok, 10),
        (gate, gate_ok, 90),
        (mode, mode_ok, 10),
        (trim, trim_ok, 30),
        (handoff, handoff_ok, 10),
        (roll, roll_ok, 10),
        (project_setting, project_setting_ok, 10),
        (plan, plan_ok, 10),
        (monitor, monitor_ok, 5),
        (update, update_ok, 10),
        (nothing, no_errors_ok, 5),
    ]
    assert len(plan_steps) == len(STEPS)
    results: dict[str, dict[str, Any]] = {}
    try:
        for name, (act, check, limit) in zip(STEPS, plan_steps, strict=True):
            try:
                act()
                settle(limit)
                pump(0.1)
                check()
                results[name] = {"ok": True}
            except Exception as exc:
                results[name] = {"ok": False, "error": "".join(traceback.format_exception(exc))}
        if shots:
            for name in PAGES:
                win.go(name)
                settle(10)
                pump(0.4)
                win.grab().save(str(shots / f"{name}.png"))
    finally:
        win.quit_app()
        pump(0.2)
    return results


@pytest.fixture(scope="module")
def report(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, dict[str, Any]]]:
    if not gui.available():
        pytest.skip("GUI-Extra nicht installiert (uv sync --extra gui)")
    work = tmp_path_factory.mktemp("gui")
    shots_env = os.environ.get("HEIMDALL_GUI_SHOTS")
    shots = Path(shots_env).resolve() if shots_env else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    with pytest.MonkeyPatch.context() as mp:
        for key in [k for k in os.environ if k.startswith("HEIMDALL_")]:
            mp.delenv(key)
        mp.setenv("HEIMDALL_HOME", str(work / "home"))
        mp.setenv("LOCALAPPDATA", str(work / "appdata"))
        mp.setenv("APPDATA", str(work / "appdata"))
        mp.setenv("QT_QPA_PLATFORM", os.environ.get("QT_QPA_PLATFORM", "offscreen"))
        try:
            yield _scenario(work, shots)
        except Exception:
            pytest.fail(f"GUI-Szenario abgebrochen:\n{traceback.format_exc()}")


@pytest.mark.parametrize("step", STEPS)
def test_gui_step(report: dict[str, dict[str, Any]], step: str) -> None:
    result = report.get(step)
    assert result is not None, f"Schritt {step} wurde nicht erreicht"
    assert result["ok"], result.get("error")
