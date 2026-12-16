import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from heimdall import gui
from heimdall.cli import main
from heimdall.config import HeimdallConfig
from heimdall.gui import __main__ as gui_main
from heimdall.gui import projects, shortcut
from heimdall.gui.state_adapter import StateAdapter, countdown
from heimdall.models import LoopEvent
from heimdall.service import open_session
from heimdall.updates import update_status
from tests.conftest import FakeClock
from tests.fakes import CODER, FakeOllama, edit, make_project, offline, tags

LIMITS = "budget = { limit_5h = 1000, weekly_token_limit = 10000 }\nollama.model = 'qwen2.5:3b'\n"


@pytest.fixture(autouse=True)
def _own_store(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests schreiben nie in die echte Projektliste des Nutzers."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path_factory.mktemp("appdata")))


@pytest.fixture
def cfg(tmp_path: Path) -> HeimdallConfig:
    cfg = make_project(tmp_path, LIMITS)
    with open_session(cfg):
        pass
    return cfg


def _adapter(cfg: HeimdallConfig, **kw: Any) -> StateAdapter:
    return StateAdapter(cfg.root, **{"fetch": tags("qwen2.5:3b", CODER), **kw})


def test_snapshot_of_fresh_project(cfg: HeimdallConfig) -> None:
    snap = _adapter(cfg).snapshot()
    assert (snap.five_hour.percent, snap.weekly.percent) == (0, 0)
    assert snap.effective_status == "green" and snap.routing.target == "cloud"
    assert {r.status for r in snap.roles} == {"READY"} and not snap.can_pull
    assert snap.plan_state == "fehlt" and snap.phase == "–" and snap.blockers == []
    assert snap.last_gate == "noch kein Gate gelaufen" and "Reset in" in snap.weekly.text
    assert "keine Session" in snap.context.text and snap.cooldown_s == 0


def test_set_budget_is_visible_in_next_snapshot(cfg: HeimdallConfig) -> None:
    adapter = _adapter(cfg)
    assert "ROT" in adapter.set_budget("80%", "9500")
    snap = adapter.snapshot()
    assert (snap.five_hour.percent, snap.five_hour.level) == (80, "yellow")
    assert (snap.weekly.percent, snap.weekly.level) == (95, "red")
    assert snap.effective_status == "red" and "pausieren" in snap.agents
    assert snap.routing.target == "local"
    with pytest.raises(ValueError, match="Mindestens"):
        adapter.set_budget(" ", "")
    with pytest.raises(ValueError, match="ungültige Menge"):
        adapter.set_budget("50%", "viel")
    assert adapter.snapshot().five_hour.percent == 80  # nichts halb geschrieben
    adapter.clear_budget()
    assert adapter.snapshot().weekly.percent == 0


def test_over_budget_gauge_is_capped(cfg: HeimdallConfig) -> None:
    adapter = _adapter(cfg)
    adapter.set_budget("250%")
    snap = adapter.snapshot()
    assert snap.five_hour.percent == 100 and "250%" in snap.five_hour.text


def test_mode_gate_and_review(cfg: HeimdallConfig) -> None:
    llm = FakeOllama({"verdict": "ISSUES", "findings": ["calc.py:2 - bug"], "summary": "s"})
    adapter = _adapter(cfg, transport=llm)
    adapter.set_mode("local_only")
    assert adapter.snapshot().routing_mode == "local_only"
    assert adapter.gate().startswith("BUILD_FAILED")
    assert adapter.snapshot().last_gate.startswith("BUILD_FAILED")
    (cfg.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    assert adapter.gate().startswith("SKIP_REVIEW")
    assert "calc.py:2 - bug" in adapter.review()
    assert adapter.snapshot().tokens_saved_local == 120


def test_rollover_returns_clipboard_text(cfg: HeimdallConfig) -> None:
    text = _adapter(cfg).rollover()
    assert text == (cfg.root / ".heimdall" / "handoff.md").read_text(encoding="utf-8")


def test_resolving_blocker_resets_its_loop_series(cfg: HeimdallConfig) -> None:
    from heimdall.loopguard import LoopGuard

    event = LoopEvent(tool_name="Bash", error_signature="KeyError", session="s1")
    with open_session(cfg) as s:
        guard = LoopGuard(s.con, 2, s.state)
        guard.record(event)
        guard.record(event)
    adapter = _adapter(cfg)
    snap = adapter.snapshot()
    assert len(snap.blockers) == 1 and snap.loops_caught == 1
    adapter.resolve_blocker(snap.blockers[0].id)
    assert adapter.snapshot().blockers == []
    with open_session(cfg) as s:
        assert not LoopGuard(s.con, 2).is_blocked("s1")
    with pytest.raises(ValueError, match="Kein offener"):
        adapter.resolve_blocker(99)


def test_pull_models(cfg: HeimdallConfig) -> None:
    have = {"qwen2.5:3b"}

    def fetch(url: str, timeout: float) -> dict[str, Any]:
        return {"models": [{"name": n} for n in have]}

    def puller(url: str, payload: dict[str, Any], timeout: float, on_line: Any) -> None:
        have.add(payload["model"])
        on_line({"status": "success"})

    adapter = _adapter(cfg, fetch=fetch, puller=puller)
    assert adapter.snapshot().can_pull
    assert CODER in adapter.pull_models()
    assert not adapter.snapshot().can_pull
    assert "Alle Modelle" in adapter.pull_models()


def test_offline_shows_cooldown_and_blocks_pull(cfg: HeimdallConfig) -> None:
    adapter = _adapter(cfg, fetch=offline)
    snap = adapter.snapshot()
    assert {r.status for r in snap.roles} == {"OFFLINE"} and 0 < snap.cooldown_s <= 60
    with pytest.raises(ValueError, match="nicht erreichbar"):
        adapter.pull_models()
    old = time.time() - 120
    os.utime(cfg.circuit_file, (old, old))
    assert adapter.snapshot().cooldown_s == 0


def test_context_gauge_levels(cfg: HeimdallConfig, clock: FakeClock) -> None:
    def gauge(tokens: int, idle_min: int) -> tuple[str, bool]:
        with open_session(cfg) as s:
            s.ledger.con.execute(
                "INSERT OR REPLACE INTO transcript_cursor"
                " (session, path, offset_bytes, last_assistant_ts, context_tokens,"
                " updated, project)"
                " VALUES ('s', 'p', 0, ?, ?, ?, ?)",
                [clock.now - timedelta(minutes=idle_min), tokens, clock.now, cfg.slug],
            )
        snap = _adapter(cfg, clock=clock).snapshot()
        return snap.context.level, snap.rollover_advised

    assert gauge(30_000, 0) == ("green", False)
    assert gauge(80_000, 0) == ("yellow", False)
    assert gauge(80_000, 10) == ("red", True)


def test_switch_project(cfg: HeimdallConfig, tmp_path_factory: pytest.TempPathFactory) -> None:
    other = tmp_path_factory.mktemp("zweites")
    adapter = _adapter(cfg)
    with pytest.raises(ValueError, match="kein Ordner"):
        adapter.switch_project(str(other / "fehlt"))
    assert adapter.root == cfg.root.resolve()
    assert "globaler Modus" in adapter.switch_project(str(other))
    assert list(other.iterdir()) == []
    (other / ".heimdall").mkdir()
    adapter.switch_project(f'"{other}"')  # Windows „Als Pfad kopieren“ setzt Anführungszeichen
    assert adapter.snapshot().project == str(other.resolve())


def test_doctor_and_update(cfg: HeimdallConfig) -> None:
    text = _adapter(cfg, releases=lambda u, t: {"tag_name": "v99.0.0"}).doctor_and_update()
    assert "Doctor:" in text and "Update v99.0.0 verfügbar" in text


def test_update_status() -> None:
    assert "aktuell" in update_status("1.1.0", lambda u, t: {"tag_name": "v1.1.0"})
    assert "aktuell" in update_status("1.10.0", lambda u, t: {"tag_name": "v1.9.0"})
    assert "nicht möglich" in update_status("1.1.0", offline)
    assert "nicht möglich" in update_status("1.1.0", lambda u, t: {})


def test_countdown() -> None:
    now = datetime(2026, 12, 14, 12)
    deltas = [timedelta(days=2, hours=3), timedelta(hours=1, minutes=5), timedelta(minutes=-3)]
    assert [countdown(now + d, now) for d in deltas] == ["2 T 3 h", "1 h 5 min", "0 min"]


def test_gui_without_extra_prints_instructions(
    cfg: HeimdallConfig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gui, "available", lambda: False)
    assert main(["--root", str(cfg.root), "gui"]) == 1
    err = capsys.readouterr().err
    assert "uv sync --extra gui" in err and "Traceback" not in err


def test_core_never_imports_qt() -> None:
    import subprocess

    code = (
        "import sys, heimdall.cli, heimdall.mcp, heimdall.gui.state_adapter;"
        "sys.exit(any(m.split('.')[0] in ('PySide6', 'qfluentwidgets') for m in sys.modules))"
    )
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_delegate_from_gui(cfg: HeimdallConfig) -> None:
    adapter = _adapter(cfg, transport=FakeOllama(edit("calc.py", "a - b", "a + b")))
    with pytest.raises(ValueError, match="Mindestens eine Datei"):
        adapter.delegate("fix add", " , ")
    assert adapter.delegate("fix add", ' "calc.py"; ').startswith("STATUS: done")
    assert "a + b" in (cfg.root / "calc.py").read_text(encoding="utf-8")


def test_without_project_only_switching_works(cfg: HeimdallConfig) -> None:
    adapter = StateAdapter(None)
    for action in (adapter.snapshot, adapter.gate, adapter.doctor_and_update):
        with pytest.raises(ValueError, match="Kein Projekt gewählt"):
            action()
    adapter.switch_project(str(cfg.root))
    assert adapter.snapshot().project == str(cfg.root.resolve())
    assert projects.recent() == [cfg.root.resolve()]


def test_recent_projects(tmp_path: Path) -> None:
    assert projects.recent() == []
    roots = [tmp_path / str(i) for i in range(projects.MAX_PROJECTS + 2)]
    for root in roots:
        (root / ".heimdall").mkdir(parents=True)
        projects.remember(root)
    projects.remember(roots[-2])
    assert projects.recent()[:2] == [roots[-2], roots[-1]]
    assert len(projects.recent()) == projects.MAX_PROJECTS
    assert StateAdapter(roots[-2]).other_projects()[0] == roots[-1]
    (roots[-2] / ".heimdall").rmdir()
    assert projects.recent()[0] == roots[-2]  # ohne Einrichtung bleibt es (globaler Modus)
    roots[-2].rmdir()
    assert projects.recent()[0] == roots[-1]  # gelöschte Ordner verschwinden
    for broken in ("{", "[]", '{"projects": 1}'):
        projects.store_file().write_text(broken, encoding="utf-8")
        assert projects.recent() == []


def test_gui_outside_project_opens_last_one(
    cfg: HeimdallConfig, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Path | None] = []
    monkeypatch.setattr(gui, "launch", lambda root=None: opened.append(root))
    monkeypatch.chdir(tmp_path_factory.mktemp("leer"))
    assert main(["gui"]) == 0
    monkeypatch.chdir(cfg.root)
    assert main(["gui"]) == 0
    assert opened == [None, cfg.root.resolve()]


def test_shortcut_command(
    cfg: HeimdallConfig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(gui, "available", lambda: True)
    monkeypatch.setattr("heimdall.cli.create_shortcuts", lambda: ["C:/Heimdall.lnk"])
    assert main(["--root", str(cfg.root), "gui", "--shortcut"]) == 0
    assert "OK C:/Heimdall.lnk" in capsys.readouterr().out
    assert projects.recent() == [cfg.root.resolve()]


def test_compact_view_is_remembered(cfg: HeimdallConfig) -> None:
    assert not projects.compact()
    projects.set_compact(True)
    projects.remember(cfg.root)
    assert projects.compact() and projects.recent() == [cfg.root]


def test_snapshot_has_hourly_usage(cfg: HeimdallConfig) -> None:
    with open_session(cfg) as s:
        s.ledger.add(100, "test")  # unter der Pace von 200/h
    snap = _adapter(cfg).snapshot()
    assert len(snap.hours) == 5 and snap.hours[-1] == 100
    assert snap.max_agents == 3


def test_shortcut_needs_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(ValueError, match="nur unter Windows"):
        shortcut.create_shortcuts()


def test_start_errors_are_shown_without_console(monkeypatch: pytest.MonkeyPatch) -> None:
    shown: list[str] = []
    monkeypatch.setattr(gui, "available", lambda: False)
    monkeypatch.setattr(gui_main, "_show_error", shown.append)
    assert gui_main.main() == 1
    assert "uv sync --extra gui" in shown[0]


# --- Phase 9: globaler Modus und vollständige Steuerung ----------------------------------


def test_unmanaged_folder_reads_budget_and_refuses_project_actions(tmp_path: Path) -> None:
    folder = tmp_path / "frei"
    folder.mkdir()
    adapter = StateAdapter(folder, fetch=tags("qwen2.5:3b"))
    snap = adapter.snapshot()
    assert not snap.managed and not snap.five_hour.has_limit and "kein Limit" in snap.five_hour.text
    for action in (
        adapter.gate,
        adapter.review,
        lambda: adapter.set_phase("Phase 1"),
        lambda: adapter.add_blocker("x"),
        lambda: adapter.delegate("x", "a.py"),
        adapter.confirm_plan,
        lambda: adapter.init_config(global_=False),
    ):
        with pytest.raises(ValueError, match="eingerichteten Projekten"):
            action()
    assert "Ampel" in adapter.status_text() and adapter.stats()
    assert list(folder.iterdir()) == []
    assert "Gespeichert" in adapter.save_settings("global", {"budget.limit_5h": "4M"})
    snap = adapter.snapshot()
    assert snap.five_hour.has_limit and "4.00M" in snap.five_hour.text
    assert "Eingerichtet" in adapter.setup_project()
    assert adapter.snapshot().managed and (folder / "STATE.md").is_file()
    assert not (folder / "CLAUDE.md").exists() and not (folder / ".claude").exists()


def test_phase_steps_blockers_and_loops(cfg: HeimdallConfig) -> None:
    adapter = _adapter(cfg)
    adapter.set_phase("Phase 9 – GUI")
    adapter.add_step("Adapter fertig")
    adapter.add_blocker("Kivy fehlt")
    snap = adapter.snapshot()
    assert snap.phase == "Phase 9 – GUI" and snap.steps[-1].text == "Adapter fertig"
    assert [b.text for b in snap.blockers] == ["Kivy fehlt"]
    assert "Phase 9 – GUI" in (cfg.root / "STATE.md").read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        adapter.set_phase("  ")
    assert "0 Sessions" in adapter.reset_loops()


def test_plan_confirm_relocks(cfg: HeimdallConfig) -> None:
    adapter = _adapter(cfg)
    with pytest.raises(ValueError, match="fehlt"):
        adapter.confirm_plan()
    (cfg.root / "PLAN.md").write_text("# PLAN\n\n## Ziel\nx\n", encoding="utf-8")
    assert adapter.snapshot().plan_state == "offen"
    adapter.confirm_plan()
    assert adapter.snapshot().plan_state == "gelockt"
    with (cfg.root / "PLAN.md").open("a", encoding="utf-8") as fh:
        fh.write("\n## Phase 2 – neu\n")
    assert adapter.snapshot().plan_state == "verändert"
    adapter.confirm_plan()
    assert adapter.snapshot().plan_state == "gelockt"


def test_tools_trim_and_handoff_check(cfg: HeimdallConfig) -> None:
    adapter = _adapter(cfg)
    log = "\n".join(f"line {i}" for i in range(200)) + "\nError: boom\n"
    assert len(adapter.trim(log).splitlines()) < 60
    assert adapter.check_handoff("STATUS: done\nFILES: a.py\nDELTA:\n- ok").startswith("gültig")
    assert "verletzt" in adapter.check_handoff("irgendwas")
    with pytest.raises(ValueError):
        adapter.trim(" ")


def test_rollover_with_goal_and_build_only_gate(cfg: HeimdallConfig) -> None:
    adapter = _adapter(cfg)
    text = adapter.rollover("Ziel X", "Weiter mit Y")
    assert "Ziel X" in text and "Weiter mit Y" in text
    assert "BUILD_FAILED" in adapter.gate(build_only=True)
