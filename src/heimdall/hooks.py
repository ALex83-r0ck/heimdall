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

from heimdall.loopguard import LoopGuard
from heimdall.models import GateResult, GateVerdict, LoopEvent, LoopStatus
from heimdall.smart import Compressor
from heimdall.state import BudgetLedger, estimate_tokens
from heimdall.trim import ERROR_RE

FILE_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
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


class HookOutput(BaseModel):
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""

    @classmethod
    def with_json(cls, **payload: Any) -> "HookOutput":
        return cls(stdout=json.dumps(payload, ensure_ascii=False))


ALLOW = HookOutput()


def error_signature(text: str) -> str:
    """Letzte Fehlerzeile (stabiler als Zusammenfassungen mit Laufzeiten), sonst erste Zeile."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = [line for line in lines if ERROR_RE.search(line)]
    return (errors[-1] if errors else lines[0] if lines else "")[:300]


def _target(tool_input: dict[str, Any]) -> str:
    for key in ("file_path", "notebook_path", "command", "path", "url"):
        if isinstance(tool_input.get(key), str):
            return str(tool_input[key])[:300]
    return json.dumps(tool_input, sort_keys=True, default=str)[:300]


def to_loop_event(inp: HookInput, signature: str | None = None) -> LoopEvent | None:
    """Nur Fehler (PostToolUseFailure) und Dateiänderungen zählen, sonst nichts.

    `signature` (normalized_signature aus Ollama) ersetzt die heuristische Fehlersignatur.
    """
    base = {"tool_name": inp.tool_name or "unknown", "session": inp.session_id}
    if inp.hook_event_name == "PostToolUseFailure":
        return LoopEvent(
            **base,
            target=_target(inp.tool_input),
            error_signature=signature or error_signature(inp.error or ""),
        )
    if inp.tool_name in FILE_TOOLS:
        change = json.dumps(inp.tool_input, sort_keys=True, default=str)
        digest = hashlib.sha256(change.encode()).hexdigest()[:16]
        return LoopEvent(**base, target=_target(inp.tool_input), error_signature=f"change:{digest}")
    return None


def _blocked_output(event: LoopEvent, streak: int) -> HookOutput:
    msg = (
        f"Heimdall LoopGuard: {event.tool_name} @ {event.target or '-'} "
        f"{streak}× ohne Fortschritt ({event.error_signature[:160]}). "
        "Blocker in STATE.md eingetragen – bitte Ansatz prüfen und manuell fortsetzen "
        f"(Reset: `heimdall loop progress --session {event.session}`)."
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


def post_tool_use(
    inp: HookInput, guard: LoopGuard, compress: Compressor, ledger: BudgetLedger | None = None
) -> HookOutput:
    failure = inp.hook_event_name == "PostToolUseFailure"
    smart = compress(inp.error) if failure and inp.error and compress.wants(inp.error) else None
    digest = smart.digest if smart else None

    event = to_loop_event(inp, digest.normalized_signature if digest else None)
    if event is not None:
        verdict = guard.record(event)
        if verdict.status is LoopStatus.BLOCKED:
            return _blocked_output(event, verdict.streak)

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

    updated = (
        _compressed_bash_output(inp.tool_response, compress) if inp.tool_name == "Bash" else None
    )
    if ledger is not None:
        payload = updated if updated is not None else inp.tool_response
        text = payload if isinstance(payload, str) else json.dumps(payload, default=str)
        ledger.add(estimate_tokens(text or ""), f"tool:{inp.tool_name}", estimated=True)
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
            error_signature=failed.signature or error_signature(failed.excerpt),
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
