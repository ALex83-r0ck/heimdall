"""Optionale Qt-Oberfläche (PySide6 + Fluent, `uv sync --extra gui`). Importiert Qt nie direkt."""

from importlib.util import find_spec
from pathlib import Path

MISSING_EXTRA = (
    "Die GUI ist nicht installiert. Nachinstallieren mit:\n"
    "  uv sync --extra gui\n"
    "bzw. bei Installation als uv-Tool:\n"
    '  uv tool install "heimdall[gui] @ git+https://github.com/ALex83-r0ck/heimdall"'
)


def available() -> bool:
    return all(find_spec(name) is not None for name in ("PySide6", "qfluentwidgets"))


def launch(root: Path | None = None) -> None:
    """Startet die App; wirft ValueError mit Anleitung, wenn das Extra fehlt.

    Ohne `root` öffnet sie das zuletzt genutzte Projekt, sonst den Projektdialog.
    """
    if not available():
        raise ValueError(MISSING_EXTRA)
    from heimdall.gui import projects
    from heimdall.gui.state_adapter import StateAdapter

    if root is None:
        root = next(iter(projects.recent()), None)
    adapter = StateAdapter(root)
    if adapter.root is not None:
        projects.remember(adapter.root)
    from heimdall.gui.app import run_app

    run_app(adapter)
