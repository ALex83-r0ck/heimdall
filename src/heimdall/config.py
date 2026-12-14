"""Konfiguration aus `[tool.heimdall]` in pyproject.toml."""

import tomllib
from pathlib import Path
from typing import Self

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


def load_config(root: Path) -> HeimdallConfig:
    data: dict[str, object] = {}
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        with pyproject.open("rb") as fh:
            data = tomllib.load(fh).get("tool", {}).get("heimdall", {})
    return HeimdallConfig.model_validate({**data, "root": root})
