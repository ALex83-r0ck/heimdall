"""`heimdall init-config`: kommentierte `.heimdall/config.toml` + lokale Modellerkennung.

Alle Werte werden auskommentiert geschrieben: die Datei überschreibt `[tool.heimdall]`
aus pyproject.toml, aktive Defaults würden Projektwerte also stillschweigend ersetzen.
Aktiv gesetzt wird nur ein automatisch erkanntes Ollama-Modell (`--auto-model`).
"""

import json
import re
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from heimdall.config import HeimdallConfig, OllamaConfig, global_dir, load_config, load_global
from heimdall.smart import http_get_json

# (url, timeout_s) -> JSON-Antwort; austauschbar für Tests.
Fetch = Callable[[str, float], dict[str, Any]]

CONFIG_NAME = "config.toml"
MAX_PARAMS_B = 8.0  # Triage-Modelle sollen klein und schnell sein
EMBED_FAMILIES = {"bert", "nomic-bert"}

COMMENTS: dict[str, str] = {
    "": "Heimdall – lokale Konfiguration (überschreibt [tool.heimdall] aus pyproject.toml).\n"
    "Alle Werte sind die Defaults; zum Ändern Zeile einkommentieren.",
    "db_path": "DuckDB-Ledger (relativ zum Projekt-Root)",
    "state_file": "Datei mit dem verwalteten STATE-Block",
    "loop_threshold": "LoopGuard: gleiche Fehler/Änderungen in Folge bis BLOCKED",
    "token_budget_5h": "veraltet – stattdessen budget.limit_5h",
    "trim": "Ingress-Trimmer für lange Ausgaben",
    "gate": "Phase-Gate: Build-Checks (fail-fast) und Event-Schwelle",
    "gate.min_changed_lines": "Mindestanzahl geänderter Zeilen für ein Review",
    "ollama": "Lokale Vorauswertung – Endpoint muss localhost sein (Tier-0-Daten bleiben lokal)",
    "ollama.model": "Modell für Log-Verdichtung; `heimdall doctor` prüft, ob es gepullt ist",
    "ollama.fast_model": "neuer Name für `model` (hat Vorrang, falls gesetzt)",
    "ollama.coder_model": "lokale Paket-Abarbeitung (`heimdall delegate`)",
    "ollama.review_model": "lokales Diff-Review (`heimdall review --local`)",
    "ollama.generate_timeout_s": "Zeitlimit je Coder-/Review-Antwort",
    "ollama.num_ctx": "Kontextfenster für Coder/Review; größer = mehr RAM/VRAM",
    "ollama.timeout_s": "danach deterministischer Fallback (Kaltstart dauert oft länger)",
    "budget": "Token-Budget im 5h-Fenster (Pace = limit_5h / 5 pro Stunde)",
    "budget.limit_5h": "z. B. 2000000; ohne Limit nur Burn-Rate",
    "budget.weekly_token_limit": "7-Tage-Kontingent; die strengere Ampel gilt",
    "budget.weekly_reset_weekday": "Wochentag 0 (Montag) bis 6 (Sonntag), Ortszeit",
    "budget.agents_green": "empfohlene parallele Sub-Agents je Ampelfarbe",
    "cache": "Context-/Cache-Watcher für Rollover-Hinweise",
    "cache.ttl_s": "Prompt-Cache gilt danach als kalt",
}


class LocalModel(BaseModel):
    name: str
    family: str = ""
    params_b: float | None = None


def with_tag(name: str) -> str:
    return name if ":" in name else f"{name}:latest"


def _params_b(size: Any) -> float | None:
    m = re.fullmatch(r"\s*([\d.]+)\s*([KMB])\s*", str(size or ""), re.IGNORECASE)
    if not m:
        return None
    scale = {"K": 1e-6, "M": 1e-3, "B": 1.0}[m.group(2).upper()]
    return float(m.group(1)) * scale


def list_models(cfg: OllamaConfig, fetch: Fetch | None = None) -> list[LocalModel]:
    """Lokal gepullte Modelle; wirft OSError/ValueError, wenn Ollama nicht antwortet."""
    get = fetch or http_get_json  # erst zur Laufzeit auflösen (monkeypatch-bar)
    data = get(cfg.endpoint.rstrip("/") + "/api/tags", min(cfg.timeout_s, 3.0))
    raw = data.get("models")
    found: dict[str, LocalModel] = {}
    for m in raw if isinstance(raw, list) else []:
        if not isinstance(m, dict) or not (m.get("name") or m.get("model")):
            continue
        raw_details = m.get("details")
        details: dict[str, Any] = raw_details if isinstance(raw_details, dict) else {}
        name = with_tag(str(m.get("name") or m.get("model")))
        found[name] = LocalModel(
            name=name,
            family=str(details.get("family") or ""),
            params_b=_params_b(details.get("parameter_size")),
        )
    return sorted(found.values(), key=lambda lm: lm.name)


def suitable(models: list[LocalModel]) -> list[str]:
    """Kleine Text-Modelle; Embedding-Modelle scheiden aus."""
    return [
        m.name
        for m in models
        if "embed" not in m.name.lower()
        and m.family.lower() not in EMBED_FAMILIES
        and (m.params_b is None or m.params_b <= MAX_PARAMS_B)
    ]


ModelStatus = Literal["ok", "missing", "auto", "offline", "disabled"]


class ModelCheck(BaseModel):
    configured: str
    status: ModelStatus
    available: list[str] = []
    candidates: list[str] = []

    @property
    def detected(self) -> str | None:
        """Eindeutiger Ersatz, wenn das konfigurierte Modell fehlt."""
        return self.candidates[0] if len(self.candidates) == 1 else None


def check_model(cfg: OllamaConfig, fetch: Fetch | None = None) -> ModelCheck:
    if not cfg.enabled:
        return ModelCheck(configured=cfg.fast, status="disabled")
    try:
        models = list_models(cfg, fetch)
    except (OSError, ValueError):
        return ModelCheck(configured=cfg.fast, status="offline")
    names = [m.name for m in models]
    if with_tag(cfg.fast) in names:
        return ModelCheck(configured=cfg.fast, status="ok", available=names)
    return ModelCheck(
        configured=cfg.fast, status="missing", available=names, candidates=suitable(models)
    )


# --- TOML-Ausgabe ---------------------------------------------------------------------


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, Path):
        return json.dumps(value.as_posix())
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"nicht serialisierbar: {value!r}")


def _comment(key: str) -> list[str]:
    return [f"# {line}".rstrip() for line in COMMENTS[key].splitlines()] if key in COMMENTS else []


def _key(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)


def _table(path: str, values: dict[str, Any], active: dict[str, Any]) -> list[str]:
    """Ein TOML-Table; Header ist nur aktiv, wenn darin ein Wert aktiv ist."""
    scalars = {k: v for k, v in values.items() if not isinstance(v, dict)}
    nested = {k: v for k, v in values.items() if isinstance(v, dict)}
    lines: list[str] = []
    if path:
        lines += ["", *_comment(path)]
        has_active = any(f"{path}.{k}" in active for k in scalars)
        lines.append(f"{'' if has_active else '# '}[{path}]")
    for key, value in scalars.items():
        dotted = f"{path}.{key}" if path else key
        if dotted in active:
            lines.append(f"{_key(key)} = {_toml_value(active[dotted])}")
            continue
        note = _comment(dotted)
        if value is None:
            lines += note or [f"# {key}: optional"]
            lines.append(f"# {_key(key)} =")
        else:
            lines += note
            lines.append(f"# {_key(key)} = {_toml_value(value)}")
    for key, value in nested.items():
        lines += _table(f"{path}.{key}" if path else key, value, active)
    return lines


GLOBAL_COMMENT = (
    "Heimdall – globale Konfiguration für alle Projekte (Projektwerte haben Vorrang).\n"
    "Alle Werte sind die Defaults; zum Ändern Zeile einkommentieren."
)


def render_config(active: dict[str, Any] | None = None, *, global_: bool = False) -> str:
    # Pfade sind projektbezogen und haben in der globalen Datei nichts zu suchen.
    hidden = {"root", "db_path", "state_file"} if global_ else {"root"}
    defaults = HeimdallConfig().model_dump(exclude=hidden)
    top = {k: v for k, v in defaults.items() if not isinstance(v, dict)}
    tables = {k: v for k, v in defaults.items() if isinstance(v, dict)}
    head = [f"# {x}" for x in GLOBAL_COMMENT.splitlines()] if global_ else _comment("")
    lines = [*head, *_table("", top, active or {})]
    for name, values in tables.items():
        lines += _table(name, values, active or {})
    return "\n".join(lines) + "\n"


class InitConfigResult(BaseModel):
    path: Path
    written: bool = False
    backup: Path | None = None
    model: ModelCheck
    active_model: str
    hint: str = ""


_HEADER = re.compile(r"^\s*(#\s*)?\[([\w.]+)\]\s*$")


def set_model(text: str, model: str, key: str = "model") -> str:
    """Setzt nur `[ollama] <key>`; alle anderen Zeilen bleiben unverändert."""
    pattern = re.compile(rf"^\s*(#\s*)?{re.escape(key)}\s*=")
    lines = text.splitlines(keepends=True)
    nl = "\r\n" if "\r\n" in text else "\n"
    entry = f"{key} = {_toml_value(model)}{nl}"
    header = next(
        (i for i, ln in enumerate(lines) if (m := _HEADER.match(ln)) and m.group(2) == "ollama"),
        None,
    )
    if header is None:
        sep = "" if not text or text.endswith(("\n", "\r")) else nl
        out = text + sep + f"{nl}[ollama]{nl}" + entry
    else:
        lines[header] = f"[ollama]{nl}"
        end = next(
            (i for i in range(header + 1, len(lines)) if _HEADER.match(lines[i])), len(lines)
        )
        idx = next((i for i in range(header + 1, end) if pattern.match(lines[i])), None)
        if idx is None:
            lines.insert(header + 1, entry)
        else:
            lines[idx] = entry
        out = "".join(lines)
    if tomllib.loads(out).get("ollama", {}).get(key) != model:
        raise ValueError(f"config.toml: ollama.{key} ließ sich nicht eindeutig setzen")
    return out


def init_config(
    root: Path,
    *,
    force: bool = False,
    auto_model: bool = False,
    fetch: Fetch | None = None,
    global_: bool = False,
) -> InitConfigResult:
    path = (global_dir() if global_ else root / ".heimdall") / CONFIG_NAME
    exists = path.is_file()
    if exists and not force and not auto_model:
        raise ValueError(f"{path} existiert bereits (überschreiben mit --force)")
    patch = exists and not force  # vorhandene Datei: nur ollama.model anpassen
    if global_:
        cfg = HeimdallConfig.model_validate(load_global() if patch else {})
    else:
        cfg = load_config(root, include_local=patch)
    check = check_model(cfg.ollama, fetch)
    detected = check.detected if auto_model else None
    if detected:
        check = check.model_copy(update={"status": "auto"})
    result = InitConfigResult(
        path=path,
        model=check,
        active_model=detected or cfg.ollama.fast,
        hint=model_hint(check),
    )
    key = "fast_model" if cfg.ollama.fast_model else "model"  # fast_model hat Vorrang
    if patch:
        if not detected:
            return result  # nichts zu tun – Datei bleibt unangetastet
        text = set_model(path.read_bytes().decode("utf-8"), detected, key)
    else:
        text = render_config({f"ollama.{key}": detected} if detected else {}, global_=global_)
    HeimdallConfig.model_validate({**tomllib.loads(text), "root": root})  # nie ungültig schreiben
    path.parent.mkdir(parents=True, exist_ok=True)
    if exists:
        backup = path.with_name(CONFIG_NAME + ".bak")
        backup.write_bytes(path.read_bytes())
        result.backup = backup
    path.write_bytes(text.encode("utf-8"))
    result.written = True
    return result


def model_hint(check: ModelCheck) -> str:
    if check.status == "missing":
        if check.detected:
            return (
                f"Modell {check.configured} fehlt; lokal passt genau {check.detected}"
                " → `heimdall init-config --auto-model`"
                f" oder `ollama pull {check.configured}`"
            )
        return f"Modell {check.configured} fehlt → `ollama pull {check.configured}`"
    if check.status == "offline":
        return "Ollama nicht erreichbar – Modell ungeprüft (`ollama serve`)"
    return ""
