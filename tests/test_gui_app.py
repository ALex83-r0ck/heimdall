"""Phase 9: die echte Kivy-App wird per Klick durchgespielt, jeder Schritt ist ein Test.

Kivy startet nur einmal pro Prozess, deshalb läuft das Szenario (`gui_scenario.py`) in einem
Unterprozess. Unter Linux ohne Display über `xvfb-run`; ohne Kivy oder Display wird übersprungen.
Screenshots aller Seiten: `HEIMDALL_GUI_SHOTS=<ordner> uv run pytest tests/test_gui_app.py`.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from heimdall import gui
from tests.gui_scenario import STEPS

SCENARIO = Path(__file__).with_name("gui_scenario.py")
pytestmark = pytest.mark.gui


def _command(work: Path) -> list[str]:
    shots = os.environ.get("HEIMDALL_GUI_SHOTS")
    cmd = [sys.executable, str(SCENARIO), str(work), str(work / "report.json")]
    if shots:
        Path(shots).mkdir(parents=True, exist_ok=True)
        cmd.append(str(Path(shots).resolve()))
    if sys.platform in ("win32", "darwin") or os.environ.get("DISPLAY"):
        return cmd
    if shutil.which("xvfb-run") is None:
        pytest.skip("kein Display und kein xvfb-run")
    return ["xvfb-run", "-a", "-s", "-screen 0 1400x900x24", *cmd]


@pytest.fixture(scope="module")
def report(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    if not gui.available():
        pytest.skip("GUI-Extra nicht installiert (uv sync --extra gui)")
    work = tmp_path_factory.mktemp("gui")
    env = {k: v for k, v in os.environ.items() if not k.startswith("HEIMDALL_")}
    env["PYTHONPATH"] = os.pathsep.join([str(SCENARIO.parent.parent), env.get("PYTHONPATH", "")])
    proc = subprocess.run(
        _command(work), env=env, capture_output=True, text=True, timeout=300, check=False
    )
    path = work / "report.json"
    if not path.is_file():
        tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-25:])
        pytest.fail(f"GUI-Szenario ohne Bericht beendet (Exit {proc.returncode}):\n{tail}")
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


@pytest.mark.parametrize("step", STEPS)
def test_gui_step(report: dict[str, Any], step: str) -> None:
    result = report.get(step)
    assert result is not None, f"Schritt {step} wurde nicht erreicht"
    assert result["ok"], result.get("error")
