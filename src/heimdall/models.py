"""Pydantic-V2-Datenmodelle für alle Heimdall-Komponenten."""

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    computed_field,
    model_validator,
)

_HEX = re.compile(r"0x[0-9a-fA-F]+")
_NUM = re.compile(r"\d+")
_TMP = re.compile(r"(?:/tmp|[A-Za-z]:\\[^\s]*?\\Temp)[^\s'\"]*", re.IGNORECASE)
_WS = re.compile(r"\s+")


def normalize_signature(value: str) -> str:
    """Entfernt variable Anteile (Adressen, Temp-Pfade, Zahlen/Zeilennummern)."""
    value = _TMP.sub("<tmp>", _HEX.sub("0x?", value))
    return _WS.sub(" ", _NUM.sub("#", value)).strip()


def _clip(limit: int) -> BeforeValidator:
    return BeforeValidator(lambda v: v[:limit].strip() if isinstance(v, str) else v)


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --- LoopGuard -------------------------------------------------------------


class LoopEvent(_Model):
    tool_name: str = Field(min_length=1)
    target: str = ""
    error_signature: str = ""  # deterministisch, immer aus dem Rohtext
    semantic_signature: str = ""  # normalized_signature aus Ollama, falls verfügbar
    session: str = ""  # Serien sind pro Claude-Session getrennt


class LoopStatus(StrEnum):
    OK = "OK"
    BLOCKED = "BLOCKED"


class LoopVerdict(_Model):
    status: LoopStatus
    hash: str
    streak: int
    threshold: int
    det_streak: int = 0
    sem_streak: int = 0
    matched_by: Literal["deterministic", "semantic", "both"] | None = None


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


BudgetLevel = Literal["green", "yellow", "red"]


class WeeklyStatus(_Model):
    tokens: int  # gewichtet, inkl. Kalibrierung
    limit: int | None
    used_pct: float | None
    remaining: int | None
    level: BudgetLevel
    offset: int = 0  # aktive Vorbelegung (extern verbraucht)
    resets_at: datetime  # naive UTC


_SEVERITY: dict[BudgetLevel, int] = {"green": 0, "yellow": 1, "red": 2}


class BudgetStatus(_Model):
    window_hours: int
    window_tokens: int  # gewichtet (Cache-Read/Write-Faktoren)
    hour_tokens: int  # = Burn-Rate der letzten Stunde
    budget: int | None
    hourly_pace: int | None
    over_pace: bool
    level: BudgetLevel = "green"
    used_pct: float | None = None
    remaining: int | None = None
    slices: list[int] = []  # 5 Stundenscheiben, älteste zuerst
    hours_to_exhaustion: float | None = None
    max_parallel_agents: int = 3
    offset: int = 0  # aktive 5h-Vorbelegung (extern verbraucht)
    relief_at: datetime | None = None  # ab dann fällt Verbrauch aus dem 5h-Fenster (UTC)
    weekly: WeeklyStatus | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_status(self) -> BudgetLevel:
        """Die strengere Ampel aus 5h- und Wochenfenster."""
        if self.weekly and _SEVERITY[self.weekly.level] > _SEVERITY[self.level]:
            return self.weekly.level
        return self.level


# --- Routing & Modellrollen (Phase 6) ----------------------------------------


RoutingMode = Literal["hybrid_auto", "cloud_only", "local_only"]
ModelRole = Literal["fast_model", "coder_model", "review_model"]


class RoleStatus(_Model):
    role: ModelRole
    model: str
    status: Literal["READY", "MISSING", "OFFLINE"]


class ModelsReport(_Model):
    roles: list[RoleStatus]
    pulled: list[str] = []

    @property
    def ready(self) -> bool:
        return all(r.status == "READY" for r in self.roles)


class RoutingDecision(_Model):
    mode: RoutingMode
    target: Literal["cloud", "local", "unavailable"]
    reason: str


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
    signature: str = ""  # normalized_signature aus Ollama, falls verfügbar
    det_signature: str = ""  # deterministische Signatur aus der Rohausgabe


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


class LastGate(_Model):
    verdict: str
    changed_lines: int | None
    ts: datetime


# --- Lokale Delegation & Review (Phase 6) --------------------------------------


class DelegateResult(_Model):
    status: Literal["done", "blocked"]
    files: list[str]
    attempts: int
    model: str
    loop: LoopStatus | None
    text: str  # Sub-Agent-Vertrag (STATUS/FILES/DELTA/BLOCKER)


_NO_FINDING = re.compile(
    r"(?:no|keine)\s+(?:\w+\s+)?(?:defects?|issues?|problems?|bugs?|fehler|mängel)\b[^:;]*$|none\.?$",
    re.IGNORECASE,
)


class LocalReviewResult(_Model):
    verdict: Literal["PASS", "ISSUES"]
    findings: list[Annotated[str, _clip(300)]]
    summary: Annotated[str, _clip(600)]

    @model_validator(mode="before")
    @classmethod
    def _consistent(cls, data: Any) -> Any:
        """Widersprüche kleiner Modelle zählen im Zweifel als ISSUES."""
        if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
            return data
        findings = [f for f in data["findings"] if not isinstance(f, str) or f.strip()]
        if data.get("verdict") == "PASS":  # „No defects found“ ist kein Fund
            findings = [f for f in findings if not _NO_FINDING.match(str(f))]
        if data.get("verdict") == "ISSUES" and not findings:
            findings = [data.get("summary") or "ISSUES ohne Begründung"]
        verdict = "ISSUES" if findings else data.get("verdict")
        return {**data, "findings": findings, "verdict": verdict}


class StatusReport(_Model):
    project: str
    phase: str
    plan: str
    stack: list[str]
    budget: BudgetStatus
    routing: RoutingDecision
    roles: list[RoleStatus]
    blockers: list[Blocker]
    last_gate: LastGate | None


# --- Trimmer ---------------------------------------------------------------


class TrimResult(_Model):
    text: str
    original_lines: int
    kept_lines: int
    trimmed: bool


# --- Ollama-Vorauswertung (Phase 3) ----------------------------------------


class LogDigest(_Model):
    """Kompakte Verdichtung eines Logs; Felder gedeckelt (~150 Tokens gesamt)."""

    root_cause: Annotated[str, _clip(240), Field(min_length=1)]
    location: Annotated[str, _clip(120)] = ""
    suggested_fix: Annotated[str, _clip(240)] = ""
    normalized_signature: Annotated[
        str, _clip(120), AfterValidator(normalize_signature), Field(min_length=1)
    ]


TrimSource = Literal["ollama", "fallback", "deterministic"]


class SmartResult(_Model):
    text: str
    source: TrimSource
    raw_chars: int
    out_chars: int
    digest: LogDigest | None = None
    latency_ms: int | None = None
    fallback_reason: str | None = None


class StatsSummary(_Model):
    logs_processed: int
    by_source: dict[str, int]
    raw_chars: int
    out_chars: int
    tokens_saved: int
    avg_ollama_latency_ms: int | None
    fallback_rate: float | None
    loops_detected: int
    gates: dict[str, int]
    window_tokens: int
    local_runs: dict[str, int] = {}
    local_tokens: int = 0  # von lokalen Modellen statt der Cloud verarbeitet


# --- Context, Rollover & Sub-Agent-Vertrag (Phase 4) ------------------------


class SessionContext(_Model):
    session: str
    context_tokens: int
    last_assistant_ts: datetime | None
    booked_messages: int = 0


class ContextStatus(_Model):
    session: str
    context_tokens: int
    idle_s: int | None
    cache_cold: bool
    rollover: bool
    reason: str


class HandoffCheck(_Model):
    valid: bool
    status: Literal["done", "blocked"] | None
    files: list[str]
    delta: list[str]
    blocker: str
    errors: list[str]
    warnings: list[str]
    truncated: bool
    original_chars: int
    text: str
