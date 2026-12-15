"""`heimdall delegate`: Teilpaket lokal vom Coder-Modell bearbeiten lassen.

Ablauf: Änderungen erzeugen → anwenden → Build-Gate → bei Rot Retry mit Fehlerkern.
Bleibt das Gate rot, werden alle Dateien auf den Ausgangsstand zurückgesetzt. Das Modell darf
ausschließlich die mit `--files` genannten Pfade ändern.
"""

import contextlib
import difflib
import hashlib
from collections.abc import Sequence
from functools import partial
from pathlib import Path

from pydantic import BaseModel, Field

from heimdall import contract, plan
from heimdall.config import HeimdallConfig
from heimdall.gate import Runner, run_command
from heimdall.initconfig import Fetch
from heimdall.local_llm import InvalidAnswer, Usage, generate
from heimdall.loopguard import LoopGuard
from heimdall.models import DelegateResult, GateResult, GateVerdict, LoopEvent, LoopStatus
from heimdall.routing import get_mode, installed_models, require_local
from heimdall.service import open_session, run_gate
from heimdall.smart import OllamaUnavailable, Transport, http_post_json
from heimdall.telemetry import Telemetry
from heimdall.trim import error_signature

TOOL = "heimdall:delegate"
GATE_TIMEOUT_S = 600.0  # generierter Code kann endlos laufen
MAX_REPORT_CHARS = 1200
MAX_REWRITE_LINES = 200  # kleine Modelle schreiben kurze Dateien zuverlässiger komplett neu
PROTECTED_DIRS = {".git", ".heimdall", ".claude", ".venv"}
PROTECTED_FILES = {"plan.md", "state.md", "claude.md"}

SYSTEM_PROMPT = (
    "You are a careful coding agent. Apply the task with minimal edits and reply ONLY with JSON "
    "matching the schema. Each edit has path (one of the given files), search and replace. "
    "Two kinds of edits: (1) New file or short file: search is empty and replace is the COMPLETE "
    "new file content, keeping all existing code, comments and docstrings that the task does not "
    "change. (2) Long file: search is text copied exactly from the current file, unique in it and "
    "covering every line to be replaced; replace is the new text for exactly those lines. "
    "Keep indentation intact. Never touch other files. summary: 1-3 short bullets describing "
    "what changed."
)


class FileEdit(BaseModel):
    path: str
    search: str
    replace: str


class EditPlan(BaseModel):
    edits: list[FileEdit] = Field(min_length=1)
    summary: list[str]


class EditError(ValueError):
    """Änderung passt nicht zur Datei; geht als Rückmeldung an das Modell."""


def resolve_files(root: Path, files: Sequence[str | Path]) -> dict[str, Path]:
    """Erlaubte Pfade relativ zur Projektwurzel; wirft bei Ausbruch oder geschützten Pfaden."""
    if not files:
        raise ValueError("mindestens eine Datei angeben (--files)")
    base = root.resolve()
    allowed: dict[str, Path] = {}
    for item in files:
        path = (base / item).resolve()
        if not path.is_relative_to(base):
            raise ValueError(f"{item} liegt außerhalb des Projekts")
        rel = path.relative_to(base)
        if not rel.parts or path.is_dir():
            raise ValueError(f"{item} ist keine Datei")
        if rel.parts[0].lower() in PROTECTED_DIRS or rel.as_posix().lower() in PROTECTED_FILES:
            raise ValueError(f"{item} ist geschützt und wird nicht delegiert")
        allowed[rel.as_posix()] = path
    return allowed


def _read(path: Path) -> str:
    if not path.exists():
        return ""
    try:
        return path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path.name} ist keine UTF-8-Textdatei") from exc


def apply_edits(allowed: dict[str, Path], edits: Sequence[FileEdit]) -> list[str]:
    """Alles-oder-nichts: erst im Speicher prüfen, dann schreiben (Zeilenenden bleiben)."""
    before = {rel: _read(path) for rel, path in allowed.items()}
    contents = dict(before)
    for edit in edits:
        rel = edit.path.replace("\\", "/").removeprefix("./")
        if rel not in contents:
            raise EditError(f"path {edit.path!r} is not allowed; use one of {list(allowed)}")
        search = edit.search.replace("\r\n", "\n")
        replace = edit.replace.replace("\r\n", "\n")
        text = contents[rel]
        if not search:
            if text.count("\n") > MAX_REWRITE_LINES:
                raise EditError(f"{rel} is a long file: search must quote existing text")
            if not replace.strip():
                raise EditError(f"replace for {rel} is empty, expected the full file content")
            replace = replace if replace.endswith("\n") else replace + "\n"
            contents[rel] = replace
            continue
        count = text.count(search)
        if count != 1:
            raise EditError(f"search text occurs {count} times in {rel}, must be exactly once")
        contents[rel] = text.replace(search, replace)
    changed = [rel for rel in contents if contents[rel] != before[rel]]
    if not changed:
        raise EditError("the edits do not change anything")
    for rel in changed:
        path = allowed[rel]
        crlf = path.exists() and b"\r\n" in path.read_bytes()
        text = contents[rel].replace("\n", "\r\n") if crlf else contents[rel]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    return changed


class _Backup:
    """Ausgangsstand der erlaubten Dateien, inklusive neu entstehender Ordner."""

    def __init__(self, paths: Sequence[Path]) -> None:
        self._data = {p: p.read_bytes() if p.exists() else None for p in paths}
        self._new_dirs = sorted(
            {d for p in paths for d in p.parents if not d.exists()},
            key=lambda d: len(d.parts),
            reverse=True,
        )

        self._written: dict[Path, bytes] = {}

    def remember(self, paths: Sequence[Path]) -> None:
        self._written.update({p: p.read_bytes() for p in paths})

    def line_stats(self, path: Path) -> str:
        """`+neu/−entfernt`, damit stille Löschungen beim Neuschreiben auffallen."""
        old = (self._data[path] or b"").decode("utf-8").splitlines()
        new = _read(path).splitlines()
        diff = [d[0] for d in difflib.ndiff(old, new)]
        return f"+{diff.count('+')}/−{diff.count('-')}"

    def restore(self) -> list[Path]:
        """Setzt nur eigene Schreibvorgänge zurück; liefert zwischenzeitlich fremd geänderte."""
        foreign = []
        for path, written in self._written.items():
            if not path.exists() or path.read_bytes() != written:
                foreign.append(path)
                continue
            data = self._data[path]
            if data is None:
                path.unlink()
            else:
                path.write_bytes(data)
        for folder in self._new_dirs:
            with contextlib.suppress(OSError):  # fehlt oder nicht leer
                folder.rmdir()
        return foreign


def _prompt(
    cfg: HeimdallConfig, task: str, allowed: dict[str, Path], stack: list[str], error: str
) -> str:
    parts = [f"# Task\n{task.strip()}"]
    if stack:
        parts.append("# Mandatory stack\n" + "\n".join(f"- {s}" for s in stack))
    checks = "\n".join(f"- {' '.join(cmd)}" for cmd in cfg.gate.build_commands.values())
    parts.append(f"# Checks that must pass\n{checks}")
    for rel, path in allowed.items():
        parts.append(f"# File: {rel}\n" + (_read(path) or "(empty or new file)"))
    if error:
        parts.append(f"# Previous attempt failed – fix this\n{error}")
    return "\n\n".join(parts)


def _report(
    cfg: HeimdallConfig, status: str, files: list[str], delta: list[str], blocker: str = ""
) -> str:
    bullets = [" ".join(d.split()) for d in delta]
    lines = [f"STATUS: {status}", f"FILES: {', '.join(files) or '-'}", "DELTA:"]
    # Modelltext darf die Feldstruktur des Vertrags nicht nachahmen.
    lines += [f"- {b}" for b in bullets if b and not contract.parse(b)[0]]
    if status == "blocked":
        lines.append(f"BLOCKER: {' '.join(blocker.split())}")
    limit = min(cfg.budget.subagent_max_chars, MAX_REPORT_CHARS)
    budget = cfg.budget.model_copy(update={"subagent_max_chars": limit})
    return contract.check("\n".join(lines), budget).text


def _failure(gate: GateResult) -> tuple[str, str, str]:
    """(Rückmeldung, deterministische Signatur, semantische Signatur)."""
    failed = next(c for c in gate.checks if not c.ok)
    text = f"{failed.name} exit={failed.exit_code}\n{failed.excerpt}"
    return text, failed.det_signature or error_signature(failed.excerpt), failed.signature


def delegate(
    cfg: HeimdallConfig,
    task: str,
    files: Sequence[str | Path],
    *,
    max_retries: int = 2,
    transport: Transport = http_post_json,
    fetch: Fetch | None = None,
    runner: Runner | None = None,
) -> DelegateResult:
    if not task.strip():
        raise ValueError("Aufgabe ist leer (--task)")
    if max_retries < 0:
        raise ValueError("max_retries muss >= 0 sein")
    allowed = resolve_files(cfg.root, files)
    model = cfg.ollama.coder_model
    target = ", ".join(allowed)
    key = hashlib.sha256(f"{task.strip()}\x1f{target}".encode()).hexdigest()[:12]
    loop_session = f"delegate-{key}"

    def blocked(
        reason: str, delta: str = "Kein Lauf", attempts: int = 0, loop: LoopStatus | None = None
    ) -> DelegateResult:
        text = _report(cfg, "blocked", [], [delta], reason)
        return DelegateResult(
            status="blocked", files=[], attempts=attempts, model=model, loop=loop, text=text
        )

    with open_session(cfg) as s:
        mode = get_mode(s.con)
        looped = LoopGuard(s.con, cfg.loop_threshold).is_blocked(loop_session)
    if looped:
        return blocked(
            f"LoopGuard: Paket bereits {cfg.loop_threshold}× gleich gescheitert. Aufgabe anders"
            f" schneiden oder `heimdall loop progress --session {loop_session}`",
            loop=LoopStatus.BLOCKED,
        )
    try:
        installed = None if mode == "cloud_only" else installed_models(cfg.ollama, fetch)
        require_local(cfg.ollama, mode, "coder_model", installed)
    except ValueError as exc:
        return blocked(str(exc))

    stack = plan.stack(plan.read(cfg.root))
    gate_runner = runner or partial(run_command, timeout=GATE_TIMEOUT_S)
    backup = _Backup(list(allowed.values()))
    usage, attempts, done = Usage(), 0, False
    summary: list[str] = []
    changed: set[str] = set()
    foreign: list[Path] = []
    error, gate_error, det_sig, sem_sig, fatal = "", "", "", "", ""
    try:
        while attempts <= max_retries and not done:
            attempts += 1
            try:
                answer, used = generate(
                    cfg.ollama,
                    model,
                    SYSTEM_PROMPT,
                    _prompt(cfg, task, allowed, stack, error),
                    EditPlan,
                    cfg.ollama.coder_max_tokens,
                    transport,
                )
                usage = usage.plus(used)
                applied = apply_edits(allowed, answer.edits)
                backup.remember([allowed[rel] for rel in applied])
                changed |= set(applied)
            except (InvalidAnswer, EditError) as exc:
                error, det_sig, sem_sig = str(exc), str(exc), ""
                if gate_error:  # eigentliche Ursache nicht durch den Edit-Fehler verdecken
                    error += f"\nGate still fails: {gate_error}"
                continue
            except (OllamaUnavailable, ValueError) as exc:
                fatal = str(exc)  # Wiederholen hilft nicht
                break
            summary = answer.summary
            gate = run_gate(cfg, "delegate", build_only=True, runner=gate_runner)
            done = gate.verdict is not GateVerdict.BUILD_FAILED
            if not done:
                error, det_sig, sem_sig = _failure(gate)
                gate_error = error
    finally:
        if not done:
            foreign = backup.restore()

    loop: LoopStatus | None = None
    with open_session(cfg) as s:
        guard = LoopGuard(s.con, cfg.loop_threshold, s.state)
        if done:
            guard.progress(loop_session)
        elif not fatal:
            event = LoopEvent(
                tool_name=TOOL,
                target=target,
                error_signature=det_sig,
                semantic_signature=sem_sig,
                session=loop_session,
            )
            loop = guard.record(event).status
        status = "done" if done else "blocked"
        Telemetry(s.con).record_local_run("delegate", model, status, attempts, usage)
    if not done:
        delta = f"{attempts} Versuch(e) mit {model}, Dateien zurückgesetzt"
        if foreign:
            names = [p.name for p in foreign]
            delta += f" außer {', '.join(names)} (während des Laufs geändert, bitte prüfen)"
        return blocked(fatal or error, delta, attempts, loop)
    names = [rel for rel in allowed if rel in changed]
    note = f"Build-Gate grün nach {attempts} Versuch(en) mit {model}"
    lines = "Zeilen: " + ", ".join(f"{n} {backup.line_stats(allowed[n])}" for n in names)
    return DelegateResult(
        status="done",
        files=names,
        attempts=attempts,
        model=model,
        loop=None,
        text=_report(cfg, "done", names, [note, lines, *summary[:2]]),
    )
