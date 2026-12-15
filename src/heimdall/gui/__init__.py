"""Optionale KivyMD-Oberfläche (`uv sync --extra gui`). Dieses Paket importiert Kivy nie direkt."""

from importlib.util import find_spec
from pathlib import Path

MISSING_EXTRA = (
    "Die GUI ist nicht installiert. Nachinstallieren mit:\n"
    "  uv sync --extra gui\n"
    "bzw. bei Installation als uv-Tool:\n"
    '  uv tool install "heimdall[gui] @ git+https://github.com/ALex83-r0ck/heimdall"'
)


def available() -> bool:
    return all(find_spec(name) is not None for name in ("kivy", "kivymd"))


def launch(root: Path) -> None:
    """Startet die App; wirft ValueError mit Anleitung, wenn Extra oder Projekt fehlt."""
    if not available():
        raise ValueError(MISSING_EXTRA)
    from heimdall.gui.state_adapter import StateAdapter

    adapter = StateAdapter(root)
    from heimdall.gui.app import run_app

    run_app(adapter)
