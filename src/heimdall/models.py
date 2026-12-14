"""Pydantic-V2-Datenmodelle für alle Heimdall-Komponenten."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --- LoopGuard -------------------------------------------------------------


class LoopEvent(_Model):
    tool_name: str = Field(min_length=1)
    target: str = ""
    error_signature: str = ""
    session: str = ""  # Serien sind pro Claude-Session getrennt


class LoopStatus(StrEnum):
    OK = "OK"
    BLOCKED = "BLOCKED"


class LoopVerdict(_Model):
    status: LoopStatus
    hash: str
    streak: int
    threshold: int


# --- State & Budget --------------------------------------------------------


class Step(_Model):
    id: int
    ts: datetime
    phase: str | None
    text: str


class Blocker(_Model):
    id: int
    ts: datetime
    text: str


class BudgetStatus(_Model):
    window_hours: int
    window_tokens: int
    hour_tokens: int
    budget: int | None
    hourly_pace: int | None
    over_pace: bool


class StateSnapshot(_Model):
    phase: str | None
    steps: list[Step]
    blockers: list[Blocker]
    budget: BudgetStatus


# --- Phase-Gate ------------------------------------------------------------


class CheckResult(_Model):
    name: str
    command: list[str]
    exit_code: int
    ok: bool
    excerpt: str = ""


class GateVerdict(StrEnum):
    BUILD_OK = "BUILD_OK"
    BUILD_FAILED = "BUILD_FAILED"
    DIFF_RELEVANT = "DIFF_RELEVANT"
    SKIP_REVIEW = "SKIP_REVIEW"
    REVIEW_READY = "REVIEW_READY"


class GateResult(_Model):
    verdict: GateVerdict
    checks: list[CheckResult] = []
    changed_lines: int | None = None
    threshold: int | None = None

    @property
    def exit_code(self) -> int:
        """0 = weiter, 1 = Build rot, 2 = Diff zu klein (kein Review)."""
        if self.verdict is GateVerdict.BUILD_FAILED:
            return 1
        if self.verdict is GateVerdict.SKIP_REVIEW:
            return 2
        return 0


# --- Trimmer ---------------------------------------------------------------


class TrimResult(_Model):
    text: str
    original_lines: int
    kept_lines: int
    trimmed: bool
