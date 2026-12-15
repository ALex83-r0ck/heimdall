"""Claude-Code-Hook-Adapter (PostToolUse, PostToolUseFailure, Stop).

Adapter sind reine Funktionen: HookInput rein, HookOutput (stdout-JSON, stderr, Exit-Code)
raus. Entscheidungen laufen über JSON auf Exit 0, weil Claude Code nur dort
`continue`/`decision`/`updatedToolOutput` auswertet.
"""

import hashlib
import json
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict

from heimdall import contract
from heimdall.config import BudgetConfig, HeimdallConfig
from heimdall.loopguard import LoopGuard
from heimdall.models import (
    BudgetStatus,
    ContextStatus,
    GateResult,
    GateVerdict,
    HandoffCheck,
    LoopEvent,
    LoopStatus,
    RoutingDecision,
)
from heimdall.rollover import rollover_advice
from heimdall.smart import Compressor
from heimdall.state import LEVEL_LABEL
from heimdall.trim import error_signature

FILE_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
AGENT_TOOLS = {"Agent", "Task"}
GATE_TOOL = "heimdall:gate"


class HookInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    hook_event_name: str = ""
    session_id: str = ""
    cwd: str = ""
    tool_name: str = ""
    tool_input: dict[str, Any] = {}
    tool_response: Any = None
    error: str | None = None
    stop_hook_active: bool = False
    transcript_path: str = ""


class HookOutput(BaseModel):
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""

    @classmethod
    def with_json(cls, **payload: Any) -> "HookOutput":
        return cls(stdout=json.dumps(payload, ensure_ascii=False))


ALLOW = HookOutput()


def _target(tool_input: dict[str, Any]) -> str:
    for key in ("file_path", "notebook_path", "command", "path", "url"):
        if isinstance(tool_input.get(key), str):
            return str(tool_input[key])[:300]
    return json.dumps(tool_input, sort_keys=True, default=str)[:300]


def to_loop_event(inp: HookInput, semantic: str | None = None) -> LoopEvent | None:
    """Nur Fehler (PostToolUseFailure) und Dateiänderungen zählen, sonst nichts.

    Die deterministische Signatur stammt immer aus dem Rohtext; `semantic`
    (normalized_signature aus Ollama) läuft als zweite Kette daneben.
    """
    base = {"tool_name": inp.tool_name or "unknown", "session": inp.session_id}
    if inp.hook_event_name == "PostToolUseFailure":
        return LoopEvent(
            **base,
            target=_target(inp.tool_input),
            error_signature=error_signature(inp.error or ""),
            semantic_signature=semantic or "",
        )
    if inp.tool_name in FILE_TOOLS:
        change = json.dumps(inp.tool_input, sort_keys=True, default=str)
        digest = hashlib.sha256(change.encode()).hexdigest()[:16]
        return LoopEvent(**base, target=_target(inp.tool_input), error_signature=f"change:{digest}")
    return None


def _blocked_output(event: LoopEvent, streak: int, managed: bool = True) -> HookOutput:
    noted = "Blocker in STATE.md eingetragen – bitte" if managed else "Bitte"
    reset = f" (Reset: `heimdall loop progress --session {event.session}`)" if managed else ""
    msg = (
        f"Heimdall LoopGuard: {event.tool_name} @ {event.target or '-'} "
        f"{streak}× ohne Fortschritt ({event.error_signature[:160]}). "
        f"{noted} Ansatz prüfen und manuell fortsetzen{reset}."
    )
    return HookOutput.with_json(**{"continue": False, "stopReason": msg})


def _compressed_bash_output(response: Any, compress: Compressor) -> dict[str, Any] | None:
    if not isinstance(response, dict):
        return None
    updated = dict(response)
    for key in ("stdout", "stderr"):
        value = response.get(key)
        if isinstance(value, str) and compress.wants(value):
            updated[key] = compress(value).text
    return updated if updated != response else None


def _compact_agent_output(
    response: Any, budget: BudgetConfig
) -> tuple[dict[str, Any] | None, HandoffCheck | None]:
    """Agent/Task-Ergebnis über dem Limit → auf den Vertrag gestutzt (Form bleibt erhalten)."""
    if not isinstance(response, dict) or not isinstance(response.get("content"), list):
        return None, None
    blocks = response["content"]
    if not all(isinstance(b, dict) and b.get("type") == "text" for b in blocks):
        return None, None
    text = "\n".join(str(b.get("text", "")) for b in blocks)
    if len(text) <= budget.subagent_max_chars:
        return None, None
    result = contract.check(text, budget)
    return {**response, "content": [{"type": "text", "text": result.text}]}, result


def post_tool_use(
    inp: HookInput,
    guard: LoopGuard,
    compress: Compressor,
    budget: BudgetConfig | None = None,
    *,
    managed: bool = True,
) -> HookOutput:
    """`managed=False` (Projekt nicht eingerichtet): nur LoopGuard und Trimmer."""
    failure = inp.hook_event_name == "PostToolUseFailure"
    smart = compress(inp.error) if failure and inp.error and compress.wants(inp.error) else None
    digest = smart.digest if smart else None

    event = to_loop_event(inp, digest.normalized_signature if digest else None)
    if event is not None:
        verdict = guard.record(event)
        if verdict.status is LoopStatus.BLOCKED:
            return _blocked_output(event, verdict.streak, managed)

    if failure:
        if smart is None or digest is None:
            return ALLOW
        # Fehlerausgaben lassen sich nicht ersetzen, nur um die Verdichtung ergänzen.
        return HookOutput.with_json(
            hookSpecificOutput={
                "hookEventName": "PostToolUseFailure",
                "additionalContext": smart.text,
            }
        )

    if inp.tool_name in AGENT_TOOLS and managed:  # fremde Agents kennen den Vertrag nicht
        compact, result = _compact_agent_output(inp.tool_response, budget or BudgetConfig())
        if compact is None or result is None:
            return ALLOW
        note = "eingehalten" if result.valid else "verletzt"
        return HookOutput.with_json(
            systemMessage=(
                f"Heimdall: Sub-Agent-Bericht {result.original_chars} → {len(result.text)}"
                f" Zeichen (Vertrag {note})"
            ),
            hookSpecificOutput={"hookEventName": "PostToolUse", "updatedToolOutput": compact},
        )

    updated = (
        _compressed_bash_output(inp.tool_response, compress) if inp.tool_name == "Bash" else None
    )
    if updated is None:
        return ALLOW
    return HookOutput.with_json(
        hookSpecificOutput={"hookEventName": "PostToolUse", "updatedToolOutput": updated}
    )


def stop(
    inp: HookInput,
    guard: LoopGuard,
    changed_lines: Callable[[], int],
    run_gate: Callable[[], GateResult],
) -> HookOutput:
    """Rot → blockieren (Claude muss beheben); gleicher roter Stand 2× → an Nutzer eskalieren."""
    if changed_lines() == 0:
        return ALLOW  # nichts geändert → kein Build nötig

    result = run_gate()
    if result.verdict is GateVerdict.BUILD_FAILED:
        failed = next(c for c in result.checks if not c.ok)
        event = LoopEvent(
            tool_name=GATE_TOOL,
            target=failed.name,
            error_signature=failed.det_signature or error_signature(failed.excerpt),
            semantic_signature=failed.signature,
            session=inp.session_id,
        )
        verdict = guard.record(event)
        if verdict.status is LoopStatus.BLOCKED:
            return _blocked_output(event, verdict.streak)
        reason = (
            f"Heimdall Build-Gate rot ({failed.name}, exit {failed.exit_code}). "
            f"Vor Abschluss beheben:\n{failed.excerpt}"
        )
        return HookOutput.with_json(decision="block", reason=reason)

    guard.progress(inp.session_id)
    note = f"changed_lines={result.changed_lines} threshold={result.threshold}"
    return HookOutput.with_json(systemMessage=f"Heimdall: {result.verdict.value} ({note})")


def _routing_advice(route: RoutingDecision) -> str:
    if route.target == "local":
        return (
            f"Heimdall-Routing LOKAL ({route.reason}): Teilpakete per `heimdall delegate --task"
            ' "…" --files …` und Diff-Reviews per `heimdall review --local` ausführen'
            " statt über Cloud-Sub-Agents."
        )
    return f"Heimdall: lokale Delegation nicht möglich – {route.reason}."


def user_prompt_submit(
    context: ContextStatus | None,
    budget: BudgetStatus,
    route: RoutingDecision | None = None,
    cfg: HeimdallConfig | None = None,
) -> HookOutput:
    """Vor jedem Prompt: Rollover-Warnung (Kontext/Cache), Budget-Ampel und Routing."""
    user: list[str] = []
    claude: list[str] = []
    if context is not None and context.rollover:
        advice = rollover_advice(context, cfg)
        user.append(advice)
        claude.append(advice + " Weise den Nutzer kurz darauf hin.")
    if budget.effective_status != "green":
        pct = (
            f"{budget.used_pct:.0%} von 5h" if budget.used_pct is not None else "Pace überschritten"
        )
        if budget.weekly and budget.weekly.used_pct is not None:
            week = f"{budget.weekly.used_pct:.0%} der Woche"
            pct = week if budget.level == "green" else f"{pct}, {week}"
        agents = budget.max_parallel_agents
        line = (
            f"Heimdall-Budget {LEVEL_LABEL[budget.effective_status]} ({pct}): "
            f"max_parallel_agents={agents}" + (" – Sub-Agents pausieren." if agents == 0 else ".")
        )
        user.append(line)
        claude.append(line)
    if route is not None:
        advice = _routing_advice(route)
        user.append(advice)
        claude.append(advice)
    if not user:
        return ALLOW
    return HookOutput.with_json(
        systemMessage=" ".join(user),
        hookSpecificOutput={
            "hookEventName": "UserPromptSubmit",
            "additionalContext": " ".join(claude),
        },
    )
