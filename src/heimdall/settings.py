"""Einstellungen ohne Texteditor: ausgewählte Config-Werte lesen und gezielt schreiben.

Geschrieben wird nur in Heimdalls eigene Dateien (`~/.heimdall/config.toml` bzw.
`<projekt>/.heimdall/config.toml`), nie in pyproject.toml. Kommentare und alle übrigen Zeilen
bleiben erhalten; jede Änderung wird vor dem Schreiben validiert und hat ein Backup.
"""

import re
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from heimdall.config import HeimdallConfig, global_dir, is_project, load_config, load_global
from heimdall.initconfig import CONFIG_NAME, render_config, toml_value
from heimdall.state import format_tokens, parse_amount

Scope = Literal["global", "project"]
Source = Literal["Standard", "global", "pyproject.toml", "Projekt"]
Kind = Literal["amount", "int", "pct", "weekday", "hour", "text"]

WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")


class Setting(BaseModel):
    key: str  # gepunktet, z. B. "budget.limit_5h"
    label: str
    kind: Kind
    group: str
    hint: str = ""
    project_only: bool = False  # z. B. Gate-Werte: global ohne Sinn


SETTINGS: tuple[Setting, ...] = (
    Setting(
        key="budget.limit_5h",
        label="Limit 5-Stunden-Fenster",
        kind="amount",
        group="Budget",
        hint="z. B. 4M; leer = kein Limit",
    ),
    Setting(
        key="budget.weekly_token_limit",
        label="Wochenlimit",
        kind="amount",
        group="Budget",
        hint="z. B. 28M; leer = kein Limit",
    ),
    Setting(
        key="budget.weekly_reset_weekday",
        label="Wochen-Reset Tag",
        kind="weekday",
        group="Budget",
        hint="Mo … So",
    ),
    Setting(
        key="budget.weekly_reset_hour",
        label="Wochen-Reset Stunde",
        kind="hour",
        group="Budget",
        hint="0–23, Ortszeit",
    ),
    Setting(key="budget.warn_pct", label="Gelb ab", kind="pct", group="Budget", hint="z. B. 75%"),
    Setting(
        key="budget.critical_pct", label="Rot ab", kind="pct", group="Budget", hint="z. B. 90%"
    ),
    Setting(key="budget.agents_green", label="Agenten bei Grün", kind="int", group="Budget"),
    Setting(key="budget.agents_yellow", label="Agenten bei Gelb", kind="int", group="Budget"),
    Setting(key="budget.agents_red", label="Agenten bei Rot", kind="int", group="Budget"),
    Setting(
        key="ollama.fast_model",
        label="Modell Logs (schnell)",
        kind="text",
        group="Lokal",
        hint="z. B. qwen2.5-coder:3b",
    ),
    Setting(key="ollama.coder_model", label="Modell Code", kind="text", group="Lokal"),
    Setting(key="ollama.review_model", label="Modell Review", kind="text", group="Lokal"),
    Setting(
        key="ollama.endpoint",
        label="Ollama-Adresse",
        kind="text",
        group="Lokal",
        hint="nur localhost",
    ),
    Setting(
        key="ollama.generate_timeout_s", label="Zeitlimit je Antwort (s)", kind="int", group="Lokal"
    ),
    Setting(
        key="cache.context_soft_tokens",
        label="Kontext gelb ab",
        kind="amount",
        group="Kontext",
        hint="z. B. 60k",
    ),
    Setting(
        key="cache.context_hard_tokens",
        label="Rollover ab",
        kind="amount",
        group="Kontext",
        hint="z. B. 120k",
    ),
    Setting(key="cache.ttl_s", label="Cache kalt nach (s)", kind="int", group="Kontext"),
    Setting(
        key="loop_threshold",
        label="LoopGuard: Wiederholungen",
        kind="int",
        group="Qualität",
        hint="ab 2",
    ),
    Setting(key="trim.max_lines", label="Logs kürzen ab Zeilen", kind="int", group="Qualität"),
    Setting(
        key="gate.min_changed_lines",
        label="Review ab geänderten Zeilen",
        kind="int",
        group="Qualität",
        project_only=True,
    ),
    Setting(
        key="gate.diff_base",
        label="Diff-Basis",
        kind="text",
        group="Qualität",
        hint="z. B. HEAD oder main",
        project_only=True,
    ),
)
BY_KEY = {s.key: s for s in SETTINGS}


class SettingValue(BaseModel):
    setting: Setting
    value: Any
    text: str  # für das Eingabefeld
    source: Source


class SaveResult(BaseModel):
    path: Path
    backup: Path | None = None
    changed: list[str] = []
    overridden: list[str] = []  # Wert gespeichert, aber eine höhere Ebene gewinnt

    @property
    def text(self) -> str:
        if not self.changed:
            return "Keine Änderung"
        lines = [f"Gespeichert in {self.path}: {', '.join(self.changed)}"]
        if self.overridden:
            lines.append(
                "Achtung, wird von einer höheren Ebene überschrieben: " + ", ".join(self.overridden)
            )
        return "\n".join(lines)


def config_file(root: Path | None, scope: Scope) -> Path:
    if scope == "global":
        return global_dir() / CONFIG_NAME
    if root is None or not is_project(root):
        raise ValueError("Projekt-Einstellungen gibt es erst nach „Projekt einrichten“")
    return root / ".heimdall" / CONFIG_NAME


def _lookup(data: dict[str, Any], key: str) -> tuple[bool, Any]:
    node: Any = data
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    return True, node


def _read_toml(path: Path, *, strict: bool = True) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError:
        if strict:
            raise
        return {}


def format_value(setting: Setting, value: Any) -> str:
    if value is None:
        return ""
    match setting.kind:
        case "amount":
            return format_tokens(int(value))
        case "pct":
            return f"{float(value):.0%}"
        case "weekday":
            return WEEKDAYS[int(value)]
    return str(value)


def parse_value(setting: Setting, text: str) -> Any:
    """Eingabe → TOML-Wert; leer heißt „Standard verwenden“ (None)."""
    raw = text.strip()
    if not raw:
        return None
    try:
        match setting.kind:
            case "amount":
                if raw.endswith("%"):
                    raise ValueError
                return parse_amount(raw, None)
            case "pct":
                number = float(raw.rstrip("% ").replace(",", "."))
                return round(number / 100 if raw.endswith("%") or number > 1 else number, 4)
            case "weekday":
                short = raw[:2].capitalize()
                if short in WEEKDAYS:
                    return WEEKDAYS.index(short)
                day = int(raw)
                if not 0 <= day <= 6:
                    raise ValueError
                return day
            case "hour" | "int":
                return int(raw)
    except ValueError:
        example = {"amount": "4M oder 120k", "pct": "75%", "weekday": "Do"}.get(setting.kind, "3")
        raise ValueError(f"{setting.label}: ungültig {raw!r} (z. B. {example})") from None
    return raw


def current(root: Path | None) -> list[SettingValue]:
    """Wirksamer Wert je Einstellung samt Ebene, von der er stammt."""
    layers: list[tuple[Source, dict[str, Any]]] = [("global", load_global())]
    effective: dict[str, Any] = {}
    if root is not None:
        pyproject = _read_toml(root / "pyproject.toml", strict=False)
        layers.append(("pyproject.toml", pyproject.get("tool", {}).get("heimdall", {})))
        if is_project(root):
            layers.append(("Projekt", _read_toml(root / ".heimdall" / CONFIG_NAME)))
        effective = load_config(root).model_dump()
    else:
        effective = HeimdallConfig.model_validate(load_global()).model_dump()
    out: list[SettingValue] = []
    for setting in SETTINGS:
        source: Source = "Standard"
        for name, data in layers:
            if _lookup(data, setting.key)[0]:
                source = name
        value = _lookup(effective, setting.key)[1]
        if setting.key == "ollama.fast_model" and value is None:
            value = effective["ollama"]["model"]  # älterer Name, gleiche Bedeutung
        out.append(
            SettingValue(
                setting=setting, value=value, text=format_value(setting, value), source=source
            )
        )
    return out


# --- TOML gezielt ändern ------------------------------------------------------------------

_HEADER = re.compile(r"^\s*(#\s*)?\[([\w.]+)\]\s*$")


def set_value(text: str, table: str, key: str, value: Any) -> str:
    """Setzt `[table] key` (Top-Level bei leerem `table`); `None` kommentiert die Zeile aus.

    Alle anderen Zeilen bleiben unverändert, auch Kommentare und Zeilenenden.
    """
    pattern = re.compile(rf"^\s*(#\s*)?{re.escape(key)}\s*=(.*)$")
    lines = text.splitlines(keepends=True)
    nl = "\r\n" if "\r\n" in text else "\n"
    entry = f"{key} = {toml_value(value)}{nl}" if value is not None else None
    if table:
        headers = [
            (i, bool(m.group(1)))
            for i, ln in enumerate(lines)
            if (m := _HEADER.match(ln)) and m.group(2) == table
        ]
        # aktiver Kopf vor auskommentiertem: sonst entstünde die Tabelle doppelt
        header = min(headers, key=lambda h: (h[1], h[0]))[0] if headers else None
        if header is None and entry is None:
            return text
        if header is None:
            sep = "" if not text or text.endswith(("\n", "\r")) else nl
            return text + sep + f"{nl}[{table}]{nl}" + entry  # type: ignore[operator]
        start = header + 1
    else:
        header, start = None, 0
    end = next((i for i in range(start, len(lines)) if _HEADER.match(lines[i])), len(lines))
    active = next(
        (i for i in range(start, end) if (m := pattern.match(lines[i])) and not m.group(1)), None
    )
    commented = next((i for i in range(start, end) if pattern.match(lines[i])), None)
    if entry is None:
        if active is not None:
            lines[active] = "# " + lines[active].lstrip()
        return "".join(lines)
    if header is not None:
        lines[header] = f"[{table}]{nl}"
    target = active if active is not None else commented
    if target is None:
        lines.insert(start if table else end, entry)
    else:
        lines[target] = entry
    return "".join(lines)


def _patch(text: str, key: str, value: Any) -> str:
    table, _, name = key.rpartition(".")
    out = set_value(text, table, name, value)
    found, stored = _lookup(tomllib.loads(out), key)
    if (stored if found else None) != value:
        raise ValueError(f"{key} ließ sich nicht eindeutig setzen (Datei bitte prüfen)")
    return out


def save(
    root: Path | None,
    scope: Scope,
    values: dict[str, Any],
) -> SaveResult:
    """Schreibt die Werte; schlägt die Prüfung der Gesamt-Config fehl, bleibt die Datei alt."""
    for key in values:
        setting = BY_KEY.get(key)
        if setting is None:
            raise ValueError(f"Unbekannte Einstellung: {key}")
        if setting.project_only and scope == "global":
            raise ValueError(f"{setting.label} gilt nur je Projekt")
    path = config_file(root, scope)
    before = path.read_bytes() if path.is_file() else None
    text = (
        before.decode("utf-8") if before is not None else render_config(global_=scope == "global")
    )
    result = SaveResult(path=path)
    old = tomllib.loads(text)
    for key, value in values.items():
        found, stored = _lookup(old, key)
        if (stored if found else None) == value:
            continue
        text = _patch(text, key, value)
        result.changed.append(BY_KEY[key].label)
    if not result.changed:
        return result
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    try:
        _validate(root)
    except Exception as exc:
        if before is None:
            path.unlink()
        else:
            path.write_bytes(before)
        raise ValueError(f"Nicht gespeichert: {_short_error(exc)}") from exc
    if before is not None:
        result.backup = path.with_name(CONFIG_NAME + ".bak")
        result.backup.write_bytes(before)
    if root is not None:
        effective = load_config(root).model_dump()
        for key, value in values.items():
            got = _lookup(effective, key)[1]
            if value is not None and got != value:
                result.overridden.append(BY_KEY[key].label)
    return result


def _validate(root: Path | None) -> None:
    if root is None:
        HeimdallConfig.model_validate(load_global())
    else:
        load_config(root)


def _short_error(exc: Exception) -> str:
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            return "; ".join(str(e.get("msg", e)) for e in errors()[:3])
        except Exception:
            pass
    return str(exc).splitlines()[0] if str(exc) else type(exc).__name__
