"""`heimdall mcp`: MCP-Server (JSON-RPC 2.0 über stdio) für Claude Desktop.

Nur Standardbibliothek + Pydantic. Tool-Aufrufe laufen nacheinander in einem Worker-Thread,
damit `ping` auch während langer Läufe (Gate, Delegation) beantwortet wird.
"""

import json
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple, TextIO

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from heimdall import __version__, contract, plan
from heimdall.config import HeimdallConfig, is_project, load_config
from heimdall.delegate import delegate
from heimdall.gate import gate_text
from heimdall.loopguard import LoopGuard
from heimdall.models import GateVerdict, LoopEvent, LoopStatus
from heimdall.review import format_review, review_local
from heimdall.service import format_status, open_session, rollover, run_gate, status
from heimdall.smart import Compressor
from heimdall.state import budget_lines
from heimdall.telemetry import Telemetry

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")  # neueste zuerst
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: str | None = Field(
        default=None,
        description="Absoluter Projektpfad (muss mit `heimdall install` eingerichtet sein);"
        " ohne Angabe das beim Serverstart gesetzte Projekt",
    )


class LockArgs(_Args):
    plan: plan.PlanSpec
    force: bool = Field(default=False, description="Vorhandene PLAN.md ersetzen (mit Backup)")


class GateArgs(_Args):
    build_only: bool = Field(default=False, description="Nur Build-Checks, ohne Diff-Schwelle")


class DelegateArgs(_Args):
    task: str = Field(min_length=1, description="Präzise, in sich geschlossene Aufgabe")
    files: list[str] = Field(
        min_length=1, description="Dateien, die geändert werden dürfen (relativ zum Projekt)"
    )
    max_retries: int = Field(default=2, ge=0, le=5)


class ReviewArgs(_Args):
    base: str | None = Field(default=None, description="Git-Referenz für den Diff (Default HEAD)")


class LoopArgs(_Args):
    tool: str = Field(min_length=1)
    target: str = ""
    error: str = ""
    session: str = "desktop"


class TrimArgs(_Args):
    text: str
    smart: bool = Field(default=True, description="Lange Fehler-Logs lokal per Ollama verdichten")


class RolloverArgs(_Args):
    goal: str | None = None
    next_step: str | None = None


class HandoffArgs(_Args):
    text: str


class ToolResult(NamedTuple):
    text: str
    is_error: bool = False


def _status(cfg: HeimdallConfig, _: _Args) -> ToolResult:
    return ToolResult(format_status(status(cfg)))


def _lock(cfg: HeimdallConfig, args: LockArgs) -> ToolResult:
    path = plan.lock(cfg.root, args.plan, force=args.force)
    return ToolResult(f"OK {path} gelockt ({len(args.plan.phases)} Phasen)")


def _gate(cfg: HeimdallConfig, args: GateArgs) -> ToolResult:
    result = run_gate(cfg, "mcp", build_only=args.build_only)
    return ToolResult(gate_text(result), result.verdict is GateVerdict.BUILD_FAILED)


def _delegate(cfg: HeimdallConfig, args: DelegateArgs) -> ToolResult:
    result = delegate(cfg, args.task, args.files, max_retries=args.max_retries)
    return ToolResult(result.text, result.status == "blocked")


def _review(cfg: HeimdallConfig, args: ReviewArgs) -> ToolResult:
    return ToolResult(format_review(review_local(cfg, base=args.base)))


def _loop(cfg: HeimdallConfig, args: LoopArgs) -> ToolResult:
    event = LoopEvent(
        tool_name=args.tool, target=args.target, error_signature=args.error, session=args.session
    )
    with open_session(cfg) as s:
        verdict = LoopGuard(s.con, cfg.loop_threshold, s.state).record(event)
    text = f"{verdict.status.value} streak={verdict.streak}/{verdict.threshold}"
    if verdict.status is LoopStatus.BLOCKED:
        text += " – abbrechen und an den Nutzer eskalieren (Blocker steht in STATE.md)"
    return ToolResult(text)


def _trim(cfg: HeimdallConfig, args: TrimArgs) -> ToolResult:
    compress = (
        Compressor.from_config(cfg.trim, cfg.ollama, cfg.circuit_file)
        if args.smart
        else Compressor.deterministic(cfg.trim)
    )
    text = compress(args.text).text
    with open_session(cfg) as s:
        Telemetry(s.con).record_trims(compress.results, "mcp:trim")
    return ToolResult(text)


def _budget(cfg: HeimdallConfig, _: _Args) -> ToolResult:
    with open_session(cfg) as s:
        return ToolResult("\n".join(budget_lines(s.ledger.status())))


def _rollover(cfg: HeimdallConfig, args: RolloverArgs) -> ToolResult:
    return ToolResult(rollover(cfg, args.goal, args.next_step))


def _check_handoff(cfg: HeimdallConfig, args: HandoffArgs) -> ToolResult:
    result = contract.check(args.text, cfg.budget)
    return ToolResult(result.text, not result.valid)


class Tool(NamedTuple):
    description: str
    args: type[_Args]
    run: Callable[[HeimdallConfig, Any], ToolResult]
    read_only: bool = False
    needs_project: bool = False  # führt Projekt-Befehle aus oder schreibt in den Projektordner


TOOLS: dict[str, Tool] = {
    "heimdall_status": Tool(
        "Kompakter Gesamtstatus: Phase, 5h- und Wochen-Ampel, Routing-Modus, Ollama-Modelle.",
        _Args,
        _status,
        read_only=True,
    ),
    "heimdall_brainstorm_lock": Tool(
        "Schreibt das Brainstorming-Ergebnis als gelockte PLAN.md (Stack, Gate-Befehle, Phasen"
        " mit Akzeptanzkriterien). Erst nach Zustimmung des Nutzers aufrufen.",
        LockArgs,
        _lock,
        needs_project=True,
    ),
    "heimdall_gate": Tool(
        "Führt Build-Gate (Linter, Tests) und Event-Gate (Diff-Schwelle) im Projekt aus.",
        GateArgs,
        _gate,
        needs_project=True,
    ),
    "heimdall_delegate": Tool(
        "Lässt ein Teilpaket vom lokalen Coder-Modell umsetzen, inkl. Build-Gate und Retry."
        " Ergebnis im Format STATUS/FILES/DELTA/BLOCKER.",
        DelegateArgs,
        _delegate,
        needs_project=True,
    ),
    "heimdall_review_local": Tool(
        "Prüft den aktuellen Diff lokal gegen die Akzeptanzkriterien der Phase: PASS | ISSUES.",
        ReviewArgs,
        _review,
        needs_project=True,
    ),
    "heimdall_loop_record": Tool(
        "Meldet einen Fehler an den LoopGuard: OK | BLOCKED (gleicher Fehler wiederholt).",
        LoopArgs,
        _loop,
        needs_project=True,
    ),
    "heimdall_trim": Tool(
        "Verdichtet lange Logs auf den Fehlerkern (lokal, deterministischer Fallback).",
        TrimArgs,
        _trim,
    ),
    "heimdall_budget": Tool(
        "Token-Kontingent: 5h- und Wochenfenster, Burn-Rate, max_parallel_agents.",
        _Args,
        _budget,
        read_only=True,
    ),
    "heimdall_rollover": Tool(
        "Erzeugt .heimdall/handoff.md als kompakte Übergabe für eine neue Session.",
        RolloverArgs,
        _rollover,
    ),
    "heimdall_check_handoff": Tool(
        "Prüft und kürzt eine Sub-Agent-Rückgabe gegen den Vertrag.",
        HandoffArgs,
        _check_handoff,
        read_only=True,
    ),
}


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class McpServer:
    def __init__(self, root: Path) -> None:
        self._root = root

    def _config(self, project: str | None, tool: Tool) -> HeimdallConfig:
        root = self._root
        if project:
            root = Path(project)
            if not root.is_absolute():
                raise ValueError(f"project muss ein absoluter Pfad sein: {project}")
        if not root.is_dir():
            raise ValueError(f"{root} ist kein Ordner")
        # Das Gate führt Befehle aus der Projekt-Config aus: nur eingerichtete Projekte zulassen.
        # Budget, Status, Übergabe und Trimmer laufen auch im globalen Modus (ohne Dateien dort).
        if tool.needs_project and not is_project(root):
            raise ValueError(
                f"{root} ist kein Heimdall-Projekt; dort zuerst `heimdall install` ausführen"
            )
        return load_config(root.resolve())

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        tool = TOOLS.get(str(params.get("name")))
        if tool is None:
            raise _RpcError(INVALID_PARAMS, f"Unbekanntes Tool: {params.get('name')}")
        try:
            args = tool.args.model_validate(params.get("arguments") or {})
            result = tool.run(self._config(args.project, tool), args)
        except ValidationError as exc:
            lines = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5]]
            result = ToolResult("Ungültige Argumente oder Konfiguration: " + "; ".join(lines), True)
        except Exception as exc:  # Tool-Fehler dürfen den Server nie beenden
            print(f"heimdall mcp: {type(exc).__name__}: {exc}", file=sys.stderr)
            result = ToolResult(f"{type(exc).__name__}: {exc}", True)
        return {"content": [{"type": "text", "text": result.text}], "isError": result.is_error}

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        match method:
            case "initialize":
                wanted = params.get("protocolVersion")
                return {
                    "protocolVersion": (
                        wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
                    ),
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "heimdall", "version": __version__},
                    "instructions": (
                        "Vor neuer Arbeit heimdall_status aufrufen. Zeigt das Routing auf local,"
                        " Teilpakete über heimdall_delegate und Reviews über"
                        " heimdall_review_local ausführen."
                    ),
                }
            case "ping":
                return {}
            case "tools/list":
                return {
                    "tools": [
                        {
                            "name": name,
                            "description": t.description,
                            "inputSchema": t.args.model_json_schema(),
                            "annotations": {"readOnlyHint": t.read_only},
                        }
                        for name, t in TOOLS.items()
                    ]
                }
            case "tools/call":
                return self._call(params)
        raise _RpcError(METHOD_NOT_FOUND, f"Unbekannte Methode: {method}")

    def handle(self, message: Any) -> dict[str, Any] | None:
        """Eine Nachricht verarbeiten; None bei Notifications und Antworten."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, INVALID_REQUEST, "Ungültige JSON-RPC-Anfrage")
        if "method" not in message and ("result" in message or "error" in message):
            return None  # Antwort des Clients; der Server stellt selbst keine Anfragen
        request_id, method = message.get("id"), message.get("method")
        if not isinstance(method, str):
            return _error(request_id, INVALID_REQUEST, "method fehlt")
        if "id" not in message:
            return None
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return _error(request_id, INVALID_PARAMS, "params muss ein Objekt sein")
        try:
            return {"jsonrpc": "2.0", "id": request_id, "result": self._dispatch(method, params)}
        except _RpcError as exc:
            return _error(request_id, exc.code, str(exc))

    def serve(self, stdin: TextIO, stdout: TextIO) -> None:
        lock = threading.Lock()

        def send(payload: Any) -> None:
            with lock:
                # ASCII-JSON ohne Zeilenumbrüche: unabhängig von der Konsolen-Codepage.
                stdout.write(json.dumps(payload) + "\n")
                stdout.flush()

        def respond(message: Any) -> None:
            if isinstance(message, list) and message:  # Batch (MCP 2025-03-26)
                answers = [a for m in message if (a := self.handle(m)) is not None]
                if answers:
                    send(answers)
            elif (answer := self.handle(message)) is not None:
                send(answer)

        with ThreadPoolExecutor(max_workers=1) as pool:
            for line in stdin:
                if not line.strip():
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    send(_error(None, PARSE_ERROR, "Ungültiges JSON"))
                    continue
                if isinstance(message, dict) and message.get("method") != "tools/call":
                    respond(message)
                else:
                    pool.submit(respond, message)
