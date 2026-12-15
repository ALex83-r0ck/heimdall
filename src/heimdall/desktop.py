"""`heimdall install --desktop`: MCP-Server in claude_desktop_config.json registrieren."""

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from heimdall.config import HeimdallConfig
from heimdall.service import open_session

SERVER_NAME = "heimdall"
CONFIG_NAME = "claude_desktop_config.json"


class DesktopInstallResult(BaseModel):
    config_path: Path
    changed: bool
    backup: Path | None = None
    command: list[str]


def config_path(
    platform: str = sys.platform, env: Mapping[str, str] = os.environ, home: Path | None = None
) -> Path:
    home = home or Path.home()
    if platform == "win32":
        base = Path(env["APPDATA"]) if env.get("APPDATA") else home / "AppData" / "Roaming"
    elif platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = home / ".config"
    return base / "Claude" / CONFIG_NAME


def server_entry(root: Path) -> dict[str, Any]:
    """Absoluter Interpreter-Pfad: Claude Desktop startet ohne Shell-PATH (kein `uv`)."""
    return {
        "command": sys.executable,
        "args": ["-m", "heimdall", "--root", str(root.resolve()), "mcp"],
    }


def install_desktop(cfg: HeimdallConfig, path: Path | None = None) -> DesktopInstallResult:
    path = path or config_path()
    raw = path.read_bytes() if path.is_file() else b""
    try:
        data = json.loads(raw.decode("utf-8-sig")) if raw.strip() else {}
    except ValueError as exc:  # JSONDecodeError und UnicodeDecodeError
        raise ValueError(f"{path} ist kein gültiges JSON, nichts geändert: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError(f"{path}: JSON-Objekt mit Objekt `mcpServers` erwartet, nichts geändert")

    entry = server_entry(cfg.root)
    result = DesktopInstallResult(
        config_path=path, changed=False, command=[entry["command"], *entry["args"]]
    )
    with open_session(cfg):  # legt .heimdall/ an; der Server akzeptiert nur solche Projekte
        pass
    servers = data.get("mcpServers", {})
    current = servers.get(SERVER_NAME)
    # Eigene Zusätze am Eintrag (z. B. env) bleiben erhalten.
    merged = {**(current if isinstance(current, dict) else {}), **entry}
    if current == merged:
        return result
    path.parent.mkdir(parents=True, exist_ok=True)
    if raw:
        result.backup = path.with_name(CONFIG_NAME + ".bak")
        result.backup.write_bytes(raw)
    data["mcpServers"] = {**servers, SERVER_NAME: merged}
    tmp = path.with_name(CONFIG_NAME + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    result.changed = True
    return result
