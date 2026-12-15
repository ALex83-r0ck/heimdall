"""Routing-Modus (Cloud/Lokal) und Ollama-Modellrollen."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast, get_args

import duckdb

from heimdall.config import OllamaConfig
from heimdall.initconfig import Fetch, list_models, with_tag
from heimdall.models import BudgetLevel, ModelRole, RoleStatus, RoutingDecision, RoutingMode
from heimdall.smart import circuit_open, http_post_lines, trip_circuit
from heimdall.state import LEVEL_LABEL

ROUTING_MODES: tuple[RoutingMode, ...] = get_args(RoutingMode)
DEFAULT_MODE: RoutingMode = "hybrid_auto"
PULL_TIMEOUT_S = 120.0  # Pause zwischen zwei Fortschrittszeilen, nicht die Gesamtdauer

Progress = Callable[[str], None]
# (url, payload, timeout_s, on_line) -> None; austauschbar für Tests.
Puller = Callable[[str, dict[str, Any], float, Callable[[dict[str, Any]], None]], None]


def get_mode(con: duckdb.DuckDBPyConnection) -> RoutingMode:
    row = con.execute("SELECT value FROM settings WHERE key = 'routing_mode'").fetchone()
    return cast(RoutingMode, row[0]) if row and row[0] in ROUTING_MODES else DEFAULT_MODE


def set_mode(con: duckdb.DuckDBPyConnection, mode: str) -> RoutingMode:
    if mode not in ROUTING_MODES:
        raise ValueError(f"routing_mode muss einer von {', '.join(ROUTING_MODES)} sein")
    con.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('routing_mode', ?)", [mode])
    return mode


def installed_models(
    cfg: OllamaConfig, fetch: Fetch | None = None, circuit: Path | None = None
) -> set[str] | None:
    """Namen der lokal vorhandenen Modelle; None, wenn Ollama aus oder nicht erreichbar ist."""
    if not cfg.enabled or circuit_open(circuit, cfg.offline_cooldown_s):
        return None
    try:
        return {m.name for m in list_models(cfg, fetch)}
    except (OSError, ValueError):
        trip_circuit(circuit)  # nächste Abfragen nicht erneut warten lassen
        return None


def role_status(cfg: OllamaConfig, installed: set[str] | None) -> list[RoleStatus]:
    roles: dict[ModelRole, str] = {
        "fast_model": cfg.fast,
        "coder_model": cfg.coder_model,
        "review_model": cfg.review_model,
    }
    return [
        RoleStatus(
            role=role,
            model=model,
            status="OFFLINE"
            if installed is None
            else "READY"
            if with_tag(model) in installed
            else "MISSING",
        )
        for role, model in roles.items()
    ]


def require_local(
    cfg: OllamaConfig, mode: RoutingMode, role: ModelRole, installed: set[str] | None
) -> None:
    """Wirft mit Handlungsempfehlung, wenn die Rolle gerade nicht lokal nutzbar ist."""
    if mode == "cloud_only":
        raise ValueError("Routing-Modus ist cloud_only (`heimdall mode hybrid_auto`)")
    status = next(r for r in role_status(cfg, installed) if r.role == role)
    if status.status == "OFFLINE":
        raise ValueError("Ollama nicht erreichbar oder deaktiviert")
    if status.status == "MISSING":
        raise ValueError(f"Modell {status.model} fehlt (`heimdall models --pull-missing`)")


def wants_local(mode: RoutingMode, level: BudgetLevel) -> bool:
    return mode == "local_only" or (mode == "hybrid_auto" and level != "green")


def decide(mode: RoutingMode, level: BudgetLevel, roles: list[RoleStatus]) -> RoutingDecision:
    """Umgeschaltet wird nur auf ein Coder-Modell, das bereits lokal vorhanden ist."""
    coder = next(r for r in roles if r.role == "coder_model")
    if not wants_local(mode, level):
        return RoutingDecision(
            mode=mode, target="cloud", reason=f"{mode}, Ampel {LEVEL_LABEL[level]}"
        )
    if coder.status == "READY":
        return RoutingDecision(
            mode=mode, target="local", reason=f"{mode}, Ampel {LEVEL_LABEL[level]} → {coder.model}"
        )
    why = (
        "Ollama nicht erreichbar"
        if coder.status == "OFFLINE"
        else f"{coder.model} fehlt (`heimdall models --pull-missing`)"
    )
    return RoutingDecision(
        mode=mode, target="unavailable" if mode == "local_only" else "cloud", reason=why
    )


def pull_missing(
    cfg: OllamaConfig,
    roles: list[RoleStatus],
    progress: Progress = lambda _: None,
    puller: Puller | None = None,
) -> list[str]:
    """Lädt fehlende Rollen-Modelle über die lokale Ollama-API; nur auf ausdrücklichen Wunsch."""
    pull = puller or http_post_lines
    missing = list(dict.fromkeys(r.model for r in roles if r.status == "MISSING"))
    for model in missing:
        last = ""

        def on_line(data: dict[str, Any], model: str = model) -> None:
            nonlocal last
            if data.get("error"):
                raise ValueError(f"Pull von {model} fehlgeschlagen: {data['error']}")
            text = str(data.get("status") or "")
            total, done = data.get("total"), data.get("completed")
            if isinstance(total, int) and isinstance(done, int) and total:
                text = f"{text} {done * 100 // total // 10 * 10}%"
            if text and text != last:
                last = text
                progress(f"{model}: {text}")

        try:
            pull(
                cfg.endpoint.rstrip("/") + "/api/pull",
                {"model": model, "stream": True},
                PULL_TIMEOUT_S,
                on_line,
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Pull von {model} fehlgeschlagen: {exc}") from exc
        if not last.startswith("success"):
            raise ValueError(f"Pull von {model} unvollständig (letzter Status: {last or '–'})")
    return missing
