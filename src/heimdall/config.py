"""Konfiguration aus `[tool.heimdall]` in pyproject.toml."""

import tomllib
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TrimConfig(_Config):
    max_lines: int = Field(default=50, ge=10)
    head: int = Field(default=8, ge=0)
    tail: int = Field(default=8, ge=0)
    context: int = Field(default=2, ge=0)
    max_line_chars: int = Field(default=400, ge=40)

    @model_validator(mode="after")
    def _fits(self) -> Self:
        # Kopf + Ende + 2 Marker + mindestens eine Kernzeile müssen passen.
        if self.head + self.tail + 3 > self.max_lines:
            raise ValueError("head + tail + 3 muss <= max_lines sein")
        return self


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class OllamaConfig(_Config):
    enabled: bool = True
    endpoint: str = "http://127.0.0.1:11434"
    model: str = "qwen2.5-coder:3b"
    timeout_s: float = Field(default=4.0, gt=0, le=30)
    min_lines: int = Field(default=40, ge=1)
    max_tokens: int = Field(default=150, ge=32, le=512)
    input_max_lines: int = Field(default=120, ge=20)
    offline_cooldown_s: float = Field(default=60.0, ge=0)

    @model_validator(mode="after")
    def _local_only(self) -> Self:
        # Tier-0-Privacy: Logs dürfen die Maschine nie verlassen.
        url = urlparse(self.endpoint)
        if url.scheme not in ("http", "https") or url.hostname not in LOCAL_HOSTS:
            raise ValueError(
                f"ollama.endpoint muss lokal sein (localhost), nicht {self.endpoint!r}"
            )
        if url.path not in ("", "/") or url.query or url.username:
            raise ValueError("ollama.endpoint darf nur Schema, Host und Port enthalten")
        return self


TOKEN_KINDS = ("input", "output", "cache_read", "cache_write")


class BudgetConfig(_Config):
    limit_5h: int | None = Field(default=None, gt=0)
    warn_pct: float = Field(default=0.75, gt=0, lt=1)
    critical_pct: float = Field(default=0.90, gt=0, le=1)
    pace_factor: float = Field(default=1.0, gt=0)  # Stundenschwelle = limit/5 * Faktor
    weights: dict[str, float] = {
        "input": 1.0,
        "output": 1.0,
        "cache_read": 0.1,
        "cache_write": 1.25,
    }
    agents_green: int = Field(default=3, ge=0)
    agents_yellow: int = Field(default=1, ge=0)
    agents_red: int = Field(default=0, ge=0)
    subagent_max_chars: int = Field(default=1200, ge=200)
    subagent_max_delta: int = Field(default=4, ge=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.warn_pct >= self.critical_pct:
            raise ValueError("budget.warn_pct muss < critical_pct sein")
        unknown = set(self.weights) - set(TOKEN_KINDS)
        if unknown:
            raise ValueError(f"budget.weights: unbekannte Arten {sorted(unknown)}")
        if any(w < 0 for w in self.weights.values()):
            raise ValueError("budget.weights müssen >= 0 sein")
        return self


class CacheConfig(_Config):
    ttl_s: int = Field(default=300, ge=1)
    context_soft_tokens: int = Field(default=60_000, ge=1000)
    context_hard_tokens: int = Field(default=120_000, ge=1000)
    handoff_max_chars: int = Field(default=2500, ge=500)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.context_soft_tokens >= self.context_hard_tokens:
            raise ValueError("cache.context_soft_tokens muss < context_hard_tokens sein")
        return self


class GateConfig(_Config):
    build_commands: dict[str, list[str]] = {
        "ruff": ["uv", "run", "ruff", "check", "."],
        "pytest": ["uv", "run", "pytest", "-q"],
    }
    min_changed_lines: int = Field(default=15, ge=0)
    diff_base: str = "HEAD"


class HeimdallConfig(_Config):
    root: Path = Path()
    db_path: Path = Path(".heimdall/heimdall.duckdb")
    state_file: Path = Path("STATE.md")
    loop_threshold: int = Field(default=2, ge=2)
    token_budget_5h: int | None = Field(default=None, gt=0)
    trim: TrimConfig = TrimConfig()
    gate: GateConfig = GateConfig()
    ollama: OllamaConfig = OllamaConfig()
    budget: BudgetConfig = BudgetConfig()
    cache: CacheConfig = CacheConfig()

    @property
    def budget_limit(self) -> int | None:
        """`budget.limit_5h`, sonst das ältere `token_budget_5h`."""
        return self.budget.limit_5h or self.token_budget_5h

    @property
    def db_file(self) -> Path:
        return self.db_path if self.db_path.is_absolute() else self.root / self.db_path

    @property
    def state_path(self) -> Path:
        return self.state_file if self.state_file.is_absolute() else self.root / self.state_file


def find_root(start: Path) -> Path:
    """Nächstes Verzeichnis mit pyproject.toml, sonst `start`."""
    start = start.resolve()
    for candidate in (start, *start.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return start


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(root: Path, *, include_local: bool = True) -> HeimdallConfig:
    """`[tool.heimdall]` aus pyproject.toml, überschrieben von lokaler `.heimdall/config.toml`."""
    data: dict[str, Any] = {}
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        with pyproject.open("rb") as fh:
            data = tomllib.load(fh).get("tool", {}).get("heimdall", {})
    local = root / ".heimdall" / "config.toml"
    if include_local and local.is_file():
        with local.open("rb") as fh:
            data = _merge(data, tomllib.load(fh))
    return HeimdallConfig.model_validate({**data, "root": root})
