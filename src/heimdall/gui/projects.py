"""Gemerkte Projekte und Ansicht, damit die GUI ohne Projektordner im Terminal starten kann."""

import json
import os
from pathlib import Path
from typing import Any

MAX_PROJECTS = 6


def store_file() -> Path:
    """Bewusst nicht `~/.heimdall`: damit sähe das Home-Verzeichnis wie ein Projekt aus."""
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / ".config") / "Heimdall" / "gui.json"


def _load() -> dict[str, Any]:
    try:
        data = json.loads(store_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(**values: Any) -> None:
    """Komfortfunktion: Ein Schreibfehler darf die GUI nicht aufhalten."""
    target = store_file()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({**_load(), **values}, indent=2), encoding="utf-8")
    except OSError:
        return


def recent() -> list[Path]:
    """Bekannte, noch vorhandene Projekte; das zuletzt geöffnete zuerst."""
    names = _load().get("projects")
    if not isinstance(names, list):
        return []
    paths = [Path(name) for name in names if isinstance(name, str)]
    return [path for path in paths if path.is_dir()]  # auch globaler Modus ohne .heimdall/


def remember(root: Path) -> None:
    projects = [root, *(path for path in recent() if path != root)][:MAX_PROJECTS]
    _save(projects=[str(path) for path in projects])


def compact() -> bool:
    """Zuletzt als angedockter Monitor genutzt?"""
    return _load().get("compact") is True


def set_compact(value: bool) -> None:
    _save(compact=value)


def theme() -> str:
    """Farbschema: auto (wie Windows), dark oder light."""
    value = _load().get("theme")
    return value if value in ("auto", "dark", "light") else "auto"


def set_theme(value: str) -> None:
    _save(theme=value)


def update_check() -> bool:
    """Beim Start nach Updates suchen? Standard: ja."""
    return _load().get("update_check") is not False


def set_update_check(value: bool) -> None:
    _save(update_check=value)
