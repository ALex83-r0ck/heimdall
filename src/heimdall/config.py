"""Konfiguration: Defaults < `~/.heimdall/config.toml` < pyproject.toml < `.heimdall/config.toml`.

Ein Projekt gilt als eingerichtet, wenn es ein eigenes `.heimdall/` hat. Ohne Einrichtung legt
Heimdall dort nichts ab; alle Daten liegen dann unter `~/.heimdall/projects/<projekt>/`.
"""

import hashlib
import os
import re
import tomllib
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, model_validator


def global_dir() -> Path:
    """`~/.heimdall`, per HEIMDALL_HOME verlegbar."""
    custom = os.environ.get("HEIMDALL_HOME")
    return Path(custom) if custom else Path.home() / ".heimdall"


def is_project(root: Path) -> bool:
    """Eingerichtet? Der globale Ordner macht das Home-Verzeichnis nicht zum Projekt.

    `~/.heimdall` zählt auch dann nicht, wenn HEIMDALL_HOME woanders hinzeigt.
    """
    local = root / ".heimdall"
    if not local.is_dir():
        return False
    return local.resolve() not in (global_dir().resolve(), (Path.home() / ".heimdall").resolve())


def project_slug(root: Path) -> str:
    """Lesbarer, eindeutiger Ordnername je Projektpfad."""
    path = root.resolve()
    digest = hashlib.sha256(os.path.normcase(path).encode()).hexdigest()[:8]
    name = re.sub(r"[^\w-]+", "-", path.name).strip("-")[:40]
    return f"{name or 'projekt'}-{digest}"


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
    model: str = "qwen2.5-coder:3b"  # älterer Name für fast_model
    fast_model: str | None = Field(default=None, min_length=1)
    coder_model: str = Field(default="qwen2.5-coder:7b", min_length=1)
    review_model: str = Field(default="qwen2.5-coder:7b", min_length=1)
    timeout_s: float = Field(default=4.0, gt=0, le=30)
    min_lines: int = Field(default=40, ge=1)
    max_tokens: int = Field(default=150, ge=32, le=512)
    input_max_lines: int = Field(default=120, ge=20)
    offline_cooldown_s: float = Field(default=60.0, ge=0)
    generate_timeout_s: float = Field(default=300.0, gt=0, le=1800)
    num_ctx: int = Field(default=8192, ge=2048)
    coder_max_tokens: int = Field(default=3072, ge=256)
    review_max_tokens: int = Field(default=768, ge=128)

    @property
    def fast(self) -> str:
        """`fast_model`, sonst das ältere `model`."""
        return self.fast_model or self.model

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
        for model in (self.fast, self.coder_model, self.review_model):
            # Ollama reicht `…:cloud`/`…-cloud`-Modelle an entfernte Server weiter.
            if model.lower().endswith(("-cloud", ":cloud")):
                raise ValueError(f"Cloud-Modelle sind nicht erlaubt (nur lokal): {model}")
        reserved = max(self.coder_max_tokens, self.review_max_tokens)
        if reserved + 1024 > self.num_ctx:
            raise ValueError("coder_/review_max_tokens + 1024 muss <= num_ctx sein")
        return self


TOKEN_KINDS = ("input", "output", "cache_read", "cache_write")


class BudgetConfig(_Config):
    limit_5h: int | None = Field(default=None, gt=0)
    weekly_token_limit: int | None = Field(default=None, gt=0)
    weekly_reset_weekday: int = Field(default=0, ge=0, le=6)  # 0 = Montag, Ortszeit
    weekly_reset_hour: int = Field(default=0, ge=0, le=23)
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
    def managed(self) -> bool:
        """Eingerichtetes Projekt: nur hier laufen Build-Gate, STATE.md und Blocker."""
        return is_project(self.root)

    @property
    def slug(self) -> str:
        return project_slug(self.root)

    @property
    def db_file(self) -> Path:
        """LoopGuard, Telemetrie und State des Projekts."""
        if not self.managed:
            return global_dir() / "projects" / self.slug / "heimdall.duckdb"
        return self.db_path if self.db_path.is_absolute() else self.root / self.db_path

    @property
    def budget_file(self) -> Path:
        """Gemeinsames Budget aller Projekte."""
        return global_dir() / "heimdall.duckdb"

    @property
    def handoff_file(self) -> Path:
        if self.managed:
            return self.db_file.parent / "handoff.md"
        return global_dir() / "handoffs" / f"{self.slug}.md"

    @property
    def circuit_file(self) -> Path:
        """Schutzschalter: Ollama war kürzlich nicht erreichbar."""
        return self.db_file.parent / "ollama.offline"

    @property
    def state_path(self) -> Path:
        return self.state_file if self.state_file.is_absolute() else self.root / self.state_file


def find_root(start: Path) -> Path:
    """Nächstes Verzeichnis mit pyproject.toml, sonst mit `.heimdall`/`.git`, sonst `start`."""
    start = start.resolve()
    folders = (start, *start.parents)
    for candidate in folders:
        if (candidate / "pyproject.toml").is_file():
            return candidate
    for candidate in folders:
        if is_project(candidate) or (candidate / ".git").exists():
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


def load_global() -> dict[str, Any]:
    path = global_dir() / "config.toml"
    if not path.is_file():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def load_config(root: Path, *, include_local: bool = True) -> HeimdallConfig:
    """Global < `[tool.heimdall]` aus pyproject.toml < lokale `.heimdall/config.toml`."""
    data = load_global()
    managed = is_project(root)
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            with pyproject.open("rb") as fh:
                data = _merge(data, tomllib.load(fh).get("tool", {}).get("heimdall", {}))
        except tomllib.TOMLDecodeError:
            if managed:  # fremde, gerade kaputte Dateien sollen dort keinen Hook stören
                raise
    local = root / ".heimdall" / "config.toml"
    if include_local and managed and local.is_file():
        with local.open("rb") as fh:
            data = _merge(data, tomllib.load(fh))
    return HeimdallConfig.model_validate({**data, "root": root})
