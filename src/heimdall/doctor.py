"""`heimdall doctor`: Installation prüfen, Befunde als OK/WARN mit Handlungsempfehlung."""

import json
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Any

import duckdb
from pydantic import BaseModel

from heimdall.config import HeimdallConfig, load_config
from heimdall.db import SCHEMA, connect
from heimdall.installer import MARK, heimdall_hooks
from heimdall.smart import http_get_json
from heimdall.state import BEGIN, END

# (url, timeout_s) -> JSON-Antwort; austauschbar für Tests.
Fetch = Callable[[str, float], dict[str, Any]]

REQUIRED_TABLES = tuple(
    line.split("EXISTS", 1)[1].split("(", 1)[0].strip()
    for line in SCHEMA.splitlines()
    if line.startswith("CREATE TABLE IF NOT EXISTS")
)


class Level(StrEnum):
    OK = "OK"
    WARN = "WARN"


class Finding(BaseModel):
    check: str
    level: Level
    message: str
    fix: str | None = None


class DoctorReport(BaseModel):
    ok: bool
    findings: list[Finding]


def _ok(check: str, message: str) -> Finding:
    return Finding(check=check, level=Level.OK, message=message)


def _warn(check: str, message: str, fix: str) -> Finding:
    return Finding(check=check, level=Level.WARN, message=message, fix=fix)


def check_config(root: Path) -> tuple[Finding, HeimdallConfig]:
    try:
        return _ok("config", "Konfiguration gültig"), load_config(root)
    except ValueError as exc:  # TOMLDecodeError und ValidationError sind ValueErrors
        first = str(exc).strip().splitlines()
        detail = " | ".join(first[:3])
        return (
            _warn(
                "config",
                f"Konfiguration ungültig: {detail}",
                "[tool.heimdall] in pyproject.toml bzw. .heimdall/config.toml korrigieren"
                " (Defaults werden verwendet)",
            ),
            HeimdallConfig(root=root),
        )


def _with_tag(name: str) -> str:
    return name if ":" in name else f"{name}:latest"


def check_ollama(cfg: HeimdallConfig, fetch: Fetch = http_get_json) -> Finding:
    o = cfg.ollama
    if not o.enabled:
        return _ok("ollama", "deaktiviert (deterministischer Trimmer aktiv)")
    try:
        data = fetch(o.endpoint.rstrip("/") + "/api/tags", min(o.timeout_s, 3.0))
    except (OSError, ValueError) as exc:
        return _warn(
            "ollama",
            f"nicht erreichbar unter {o.endpoint} ({type(exc).__name__})",
            "`ollama serve` starten oder `ollama.enabled = false` setzen",
        )
    models = data.get("models")
    names = sorted(
        {
            _with_tag(str(m.get("name") or m.get("model")))
            for m in (models if isinstance(models, list) else [])
            if isinstance(m, dict) and (m.get("name") or m.get("model"))
        }
    )
    if _with_tag(o.model) in names:
        return _ok("ollama", f"erreichbar, Modell {o.model} vorhanden")
    fix = f"`ollama pull {o.model}`"
    if names:
        fix += f" oder `ollama.model` auf ein lokales Modell setzen ({', '.join(names[:5])})"
    return _warn("ollama", f"Modell {o.model} fehlt", fix)


def _load_settings(path: Path) -> dict[str, Any] | None:
    """Settings-JSON; {} wenn die Datei fehlt, None wenn sie ungültig ist."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _hook_events(data: dict[str, Any]) -> set[str]:
    hooks = data.get("hooks")
    events: set[str] = set()
    for event, groups in (hooks if isinstance(hooks, dict) else {}).items():
        for group in groups if isinstance(groups, list) else []:
            inner = group.get("hooks", []) if isinstance(group, dict) else []
            if any(isinstance(h, dict) and MARK in str(h.get("command", "")) for h in inner):
                events.add(event)
    return events


def _plugin_enabled(data: dict[str, Any]) -> bool:
    plugins = data.get("enabledPlugins")
    return isinstance(plugins, dict) and any(
        str(k).split("@", 1)[0] == "heimdall" and v is True for k, v in plugins.items()
    )


def check_hooks(root: Path, home: Path | None = None) -> Finding:
    found: set[str] = set()
    broken: list[str] = []
    plugin = False
    for path in (root / ".claude" / "settings.local.json", root / ".claude" / "settings.json"):
        data = _load_settings(path)
        if data is None:
            broken.append(path.name)
            continue
        found |= _hook_events(data)
        plugin |= _plugin_enabled(data)
    user = _load_settings((home or Path.home()) / ".claude" / "settings.json")
    plugin |= bool(user) and _plugin_enabled(user or {})
    if broken:
        return _warn(
            "hooks",
            f"ungültiges JSON in .claude/{', .claude/'.join(broken)}",
            "Datei reparieren, danach `heimdall install`",
        )
    if plugin and found:
        return _warn(
            "hooks",
            "Hooks doppelt registriert (Plugin + settings) → Ereignisse werden doppelt verarbeitet",
            "Einträge mit `heimdall hook` aus .claude/settings*.json entfernen"
            " oder das Plugin deaktivieren",
        )
    if plugin:
        return _ok("hooks", "über das Claude-Code-Plugin aktiv")
    missing = [e for e in heimdall_hooks("heimdall") if e not in found]
    if missing:
        return _warn(
            "hooks",
            f"fehlende Hooks: {', '.join(missing)}",
            "`heimdall install` oder Plugin installieren (`/plugin install heimdall@heimdall`)",
        )
    return _ok("hooks", f"alle Hooks eingetragen ({', '.join(sorted(found))})")


def check_db(cfg: HeimdallConfig) -> Finding:
    path = cfg.db_file
    if not path.is_file():
        return _warn("db", f"{path} fehlt", "`heimdall install`")
    try:
        con = connect(path)
        try:
            for table in REQUIRED_TABLES:
                con.execute(f"SELECT count(*) FROM {table}").fetchone()
        finally:
            con.close()
    except duckdb.Error as exc:
        return _warn(
            "db",
            f"DuckDB nicht lesbar: {str(exc).splitlines()[0]}",
            f"Hooks/Prozesse beenden; bei Defekt {path.name} löschen (wird neu angelegt)",
        )
    return _ok("db", f"DuckDB intakt ({len(REQUIRED_TABLES)} Tabellen)")


def check_state(cfg: HeimdallConfig) -> Finding:
    path = cfg.state_path
    if not path.is_file():
        return _warn("state", f"{path.name} fehlt", "`heimdall install`")
    text = path.read_text(encoding="utf-8")
    begins, ends = text.count(BEGIN), text.count(END)
    if begins == ends == 0:
        return _warn("state", "Heimdall-Marker fehlen", "`heimdall state render`")
    if begins != 1 or ends != 1 or text.find(BEGIN) > text.find(END):
        return _warn(
            "state",
            f"Marker beschädigt ({begins}× begin, {ends}× end)",
            f"Block zwischen {BEGIN} und {END} von Hand bereinigen, dann `heimdall state render`",
        )
    return _ok("state", "Marker vorhanden")


def run(root: Path, fetch: Fetch = http_get_json, home: Path | None = None) -> DoctorReport:
    config_finding, cfg = check_config(root)
    findings = [
        config_finding,
        check_ollama(cfg, fetch),
        check_hooks(cfg.root, home),
        check_db(cfg),
        check_state(cfg),
    ]
    return DoctorReport(ok=all(f.level is Level.OK for f in findings), findings=findings)


def format_report(report: DoctorReport) -> str:
    lines = []
    for f in report.findings:
        lines.append(f"{f.level.value:<4} {f.check:<7} {f.message}")
        if f.fix:
            lines.append(f"     → {f.fix}")
    return "\n".join(lines)
