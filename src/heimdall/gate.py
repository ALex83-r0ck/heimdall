"""Phase-Gate: Build-Gate (ruff, pytest) und Event-Gate (Diff-Schwelle)."""

import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from heimdall.config import GateConfig, TrimConfig
from heimdall.models import CheckResult, GateResult, GateVerdict
from heimdall.smart import Compressor
from heimdall.trim import error_signature

Runner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]

# Die GUI läuft ohne Konsole; ohne dieses Flag blitzt je Befehl ein Fenster auf.
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class GateError(RuntimeError):
    pass


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    """Beendet den eigenen Kindprozess samt Enkeln (`uv run` startet pytest als Enkel)."""
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
            creationflags=NO_WINDOW,
        )
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.kill()


def run_command(
    cmd: Sequence[str], cwd: Path, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.Popen(
            list(cmd),
            cwd=cwd,
            stdin=subprocess.DEVNULL,  # nie das stdin von Hook/MCP-Server erben
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=timeout is not None,
            creationflags=NO_WINDOW,
        )
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(list(cmd), 127, "", f"command not found: {exc}")
    with proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            proc.communicate()
            return subprocess.CompletedProcess(
                list(cmd), 124, "", f"Error: Zeitlimit von {timeout:.0f} s überschritten"
            )
        except BaseException:
            _kill_tree(proc)
            raise
    return subprocess.CompletedProcess(list(cmd), proc.returncode, out, err)


def build_gate(
    cfg: GateConfig,
    trim_cfg: TrimConfig,
    root: Path,
    runner: Runner = run_command,
    compress: Compressor | None = None,
) -> GateResult:
    """Fail-fast: bricht beim ersten roten Check ab und liefert nur den gekürzten Kern."""
    compress = compress or Compressor.deterministic(trim_cfg)
    checks: list[CheckResult] = []
    for name, cmd in cfg.build_commands.items():
        proc = runner(cmd, root)
        if proc.returncode == 0:
            checks.append(CheckResult(name=name, command=list(cmd), exit_code=0, ok=True))
            continue
        output = "\n".join(p for p in (proc.stdout, proc.stderr) if p).strip()
        smart = compress(output)
        checks.append(
            CheckResult(
                name=name,
                command=list(cmd),
                exit_code=proc.returncode,
                ok=False,
                excerpt=smart.text,
                signature=smart.digest.normalized_signature if smart.digest else "",
                det_signature=error_signature(output),
            )
        )
        return GateResult(verdict=GateVerdict.BUILD_FAILED, checks=checks)
    return GateResult(verdict=GateVerdict.BUILD_OK, checks=checks)


def has_head(root: Path, runner: Runner = run_command) -> bool:
    return runner(["git", "rev-parse", "--verify", "--quiet", "HEAD"], root).returncode == 0


def changed_lines(base: str, root: Path, runner: Runner = run_command) -> int:
    """Hinzugefügte + entfernte Zeilen ggü. `base` plus ungetrackte Dateien (Binär = 0)."""
    if base == "HEAD" and not has_head(root, runner):
        # Repo ohne ersten Commit: nur gestagte + ungetrackte Dateien zählen.
        proc = runner(["git", "diff", "--cached", "--numstat"], root)
    else:
        proc = runner(["git", "diff", "--numstat", base], root)
    if proc.returncode != 0:
        raise GateError(f"git diff fehlgeschlagen: {proc.stderr.strip()[:300]}")
    total = 0
    for line in proc.stdout.splitlines():
        added, removed, *_ = line.split("\t")
        total += sum(int(x) for x in (added, removed) if x.isdigit())
    return total + _untracked_lines(root, runner)


def in_git_repo(root: Path, runner: Runner = run_command) -> bool:
    return runner(["git", "rev-parse", "--is-inside-work-tree"], root).returncode == 0


def untracked_files(root: Path, runner: Runner = run_command) -> list[str]:
    proc = runner(["git", "ls-files", "--others", "--exclude-standard", "-z"], root)
    if proc.returncode != 0:
        raise GateError(f"git ls-files fehlgeschlagen: {proc.stderr.strip()[:300]}")
    return [name for name in proc.stdout.split("\0") if name]


def _untracked_lines(root: Path, runner: Runner) -> int:
    """Neue, ungetrackte Dateien erscheinen nicht in `git diff`, zählen aber zur Phase."""
    total = 0
    for name in untracked_files(root, runner):
        try:
            data = (root / name).read_bytes()
        except OSError:
            continue
        if b"\0" not in data:  # Binärdateien zählen 0
            total += data.count(b"\n") + (0 if not data or data.endswith(b"\n") else 1)
    return total


def event_gate(
    cfg: GateConfig, root: Path, runner: Runner = run_command, base: str | None = None
) -> GateResult:
    lines = changed_lines(base or cfg.diff_base, root, runner)
    relevant = lines >= cfg.min_changed_lines
    return GateResult(
        verdict=GateVerdict.DIFF_RELEVANT if relevant else GateVerdict.SKIP_REVIEW,
        changed_lines=lines,
        threshold=cfg.min_changed_lines,
    )


def phase_gate(
    cfg: GateConfig,
    trim_cfg: TrimConfig,
    root: Path,
    runner: Runner = run_command,
    base: str | None = None,
    compress: Compressor | None = None,
) -> GateResult:
    """Stufe 1 vor Stufe 2: ein Review wird nie bei rotem Build freigegeben."""
    build = build_gate(cfg, trim_cfg, root, runner, compress)
    if build.verdict is GateVerdict.BUILD_FAILED:
        return build
    event = event_gate(cfg, root, runner, base)
    verdict = (
        GateVerdict.REVIEW_READY
        if event.verdict is GateVerdict.DIFF_RELEVANT
        else GateVerdict.SKIP_REVIEW
    )
    return GateResult(
        verdict=verdict,
        checks=build.checks,
        changed_lines=event.changed_lines,
        threshold=event.threshold,
    )


def gate_text(r: GateResult) -> str:
    lines = [r.verdict.value]
    if r.changed_lines is not None:
        lines[0] += f" changed_lines={r.changed_lines} threshold={r.threshold}"
    for c in r.checks:
        if not c.ok:
            lines += [f"[{c.name}] exit={c.exit_code}", c.excerpt]
    return "\n".join(lines)
