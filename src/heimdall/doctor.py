"""`heimdall doctor`: Installation prüfen, Befunde als OK/WARN mit Handlungsempfehlung."""

import json
import re
import time
from enum import StrEnum
from pathlib import Path
from typing import Any

import duckdb
from pydantic import BaseModel

from heimdall import __version__
from heimdall.config import HeimdallConfig, global_dir, load_config
from heimdall.db import SCHEMA
from heimdall.initconfig import Fetch, check_model, with_tag
from heimdall.installer import MARK, heimdall_hooks
from heimdall.state import BEGIN, END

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
                "[tool.heimdall] in pyproject.toml, .heimdall/config.toml bzw."
                f" {global_dir() / 'config.toml'} korrigieren"
                " (Defaults werden verwendet)",
            ),
            HeimdallConfig(root=root),
        )


def check_ollama(cfg: HeimdallConfig, fetch: Fetch | None = None) -> Finding:
    check = check_model(cfg.ollama, fetch)
    if check.status == "disabled":
        return _ok("ollama", "deaktiviert (deterministischer Trimmer aktiv)")
    if check.status == "offline":
        return _warn(
            "ollama",
            f"nicht erreichbar unter {cfg.ollama.endpoint}",
            "`ollama serve` starten oder `ollama.enabled = false` setzen",
        )
    if check.status == "ok":
        message = f"erreichbar, Modell {check.configured} vorhanden"
        wanted = dict.fromkeys((cfg.ollama.coder_model, cfg.ollama.review_model))
        missing = [m for m in wanted if with_tag(m) not in check.available]
        if missing:  # nur für delegate/review nötig, daher kein WARN
            message += (
                f"; lokale Delegation inaktiv, {', '.join(missing)} fehlt"
                " (`heimdall models --pull-missing`)"
            )
        return _ok("ollama", message)
    if check.detected:
        fix = f"`heimdall init-config --auto-model` (erkannt: {check.detected})"
        fix += f" oder `ollama pull {check.configured}`"
    else:
        fix = f"`ollama pull {check.configured}`"
        if check.available:
            fix += (
                " oder `ollama.model` auf ein lokales Modell setzen"
                f" ({', '.join(check.available[:5])})"
            )
    return _warn("ollama", f"Modell {check.configured} fehlt", fix)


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
            "Plugin für alle Projekte installieren (`claude plugin install heimdall@heimdall`)"
            " oder `heimdall install`",
        )
    return _ok("hooks", f"alle Hooks eingetragen ({', '.join(sorted(found))})")


def plugin_versions(home: Path | None = None) -> list[str]:
    """Versionen des Heimdall-Plugins in Claude Codes Plugin-Ordner (Cache und Marketplaces)."""
    base = (home or Path.home()) / ".claude" / "plugins"
    versions: list[str] = []
    for path in base.glob("**/.claude-plugin/plugin.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("name") == "heimdall":
            version = data.get("version")
            if isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+", version):
                versions.append(version)
    return sorted(versions, key=lambda v: tuple(int(x) for x in v.split(".")))


def check_plugin_version(home: Path | None = None, current: str = __version__) -> Finding:
    """Das GUI-Update erneuert den Checkout, nicht die Plugin-Kopie, mit der die Hooks laufen."""
    versions = plugin_versions(home)
    if not versions:
        return _ok("plugin", "kein Claude-Code-Plugin gefunden (Hooks ggf. über settings)")
    newest = versions[-1]
    if tuple(int(x) for x in newest.split(".")) < tuple(int(x) for x in current.split(".")):
        return _warn(
            "plugin",
            f"Claude-Code-Plugin {newest} ist älter als Heimdall {current} – Hooks laufen alt",
            "In Claude Code `/plugin` öffnen, Marketplace „heimdall“ aktualisieren und das Plugin"
            " aktualisieren; danach Claude Code neu starten",
        )
    return _ok("plugin", f"Claude-Code-Plugin {newest}")


def _open_read_only(path: Path, retries: int = 10) -> duckdb.DuckDBPyConnection:
    for attempt in range(retries):  # ein Hook-Prozess kann die DB kurz halten
        try:
            return duckdb.connect(str(path), read_only=True)
        except duckdb.IOException:
            if attempt == retries - 1:
                raise
            time.sleep(0.2)
    raise AssertionError("unreachable")


def check_db(cfg: HeimdallConfig) -> Finding:
    path = cfg.db_file
    if not path.is_file():
        if not cfg.managed:
            return _ok("db", "Projekt nicht eingerichtet, Daten entstehen beim ersten Hook global")
        return _warn("db", f"{path} fehlt", "`heimdall install`")
    return _inspect_db("db", path)


def check_budget(cfg: HeimdallConfig) -> Finding:
    """Projektübergreifendes Budget."""
    if not cfg.budget_file.is_file():
        return _ok("budget", "gemeinsame Budget-DB entsteht beim ersten Hook")
    found = _inspect_db("budget", cfg.budget_file)
    if found.level is Level.OK and not (cfg.budget_limit and cfg.budget.weekly_token_limit):
        found.message += "; ohne Limits keine Ampel (`heimdall init-config --global`)"
    return found


def _inspect_db(check: str, path: Path) -> Finding:
    """Nur lesend prüfen: doctor migriert nichts und legt keine Tabellen an."""
    try:
        con = _open_read_only(path)
        try:
            present = {
                r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()
            }
            missing = [t for t in REQUIRED_TABLES if t not in present]
            for table in REQUIRED_TABLES:
                if table in present:
                    con.execute(f"SELECT count(*) FROM {table}").fetchone()
        finally:
            con.close()
    except duckdb.Error as exc:
        return _warn(
            check,
            f"DuckDB nicht lesbar: {str(exc).splitlines()[0]}",
            f"Hooks/Prozesse beenden; bei Defekt {path.name} löschen (wird neu angelegt)",
        )
    if missing:
        return _warn(
            check,
            f"Tabellen fehlen: {', '.join(missing)}",
            "`heimdall install` (migriert das Schema)",
        )
    return _ok(check, f"DuckDB intakt ({len(REQUIRED_TABLES)} Tabellen)")


def check_state(cfg: HeimdallConfig) -> Finding:
    if not cfg.managed:
        return _ok("state", "Projekt nicht eingerichtet, STATE.md wird nicht gepflegt")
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


def run(root: Path, fetch: Fetch | None = None, home: Path | None = None) -> DoctorReport:
    config_finding, cfg = check_config(root)
    findings = [
        config_finding,
        check_ollama(cfg, fetch),
        check_hooks(cfg.root, home),
        check_plugin_version(home),
        check_db(cfg),
        check_budget(cfg),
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
