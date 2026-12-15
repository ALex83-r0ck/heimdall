"""`heimdall review --local`: Diff-Review gegen die Akzeptanzkriterien auf Ollama."""

from pathlib import Path

from heimdall import plan
from heimdall.config import HeimdallConfig
from heimdall.gate import GateError, Runner, has_head, run_command, untracked_files
from heimdall.initconfig import Fetch
from heimdall.local_llm import InvalidAnswer, Usage, generate, prompt_budget_chars
from heimdall.models import LocalReviewResult
from heimdall.rollover import current_phase
from heimdall.routing import get_mode, installed_models, require_local
from heimdall.service import open_session
from heimdall.smart import OllamaUnavailable, Transport, http_post_json
from heimdall.telemetry import Telemetry

EXCLUDED = ("*.lock", "package-lock.json", "pnpm-lock.yaml", "*.min.js", "STATE.md")
MAX_FINDINGS = 20

SYSTEM_PROMPT = (
    "You review a git diff for a coding agent. Report only real defects in the changed lines: "
    "bugs, security problems, violated acceptance criteria. No style remarks, no praise. Reply "
    "ONLY with JSON matching the schema. Each finding: 'file:line - problem'. verdict is PASS with "
    "empty findings if there is no defect, otherwise ISSUES. The diff may be one part of a larger "
    "change: do not report criteria as missing just because this part does not cover them."
)


def collect_diff(root: Path, base: str, runner: Runner = run_command) -> list[str]:
    """Diff je Datei inkl. ungetrackter Dateien, ohne Binär- und Lock-Dateien."""
    if base.startswith("-"):
        raise ValueError(f"ungültige Git-Referenz {base!r}")
    ref = "--cached" if base == "HEAD" and not has_head(root, runner) else base
    exclude = [f":(exclude,glob)**/{pattern}" for pattern in EXCLUDED]
    cmd = ["git", "-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", ref]
    proc = runner([*cmd, "--", ".", *exclude], root)
    if proc.returncode != 0:
        raise GateError(f"git diff fehlgeschlagen: {proc.stderr.strip()[:300]}")
    parts: list[list[str]] = []
    for line in proc.stdout.splitlines():
        if line.startswith("diff --git "):
            parts.append([])
        if parts:
            parts[-1].append(line)
    sections = ["\n".join(p) for p in parts if not any(x.startswith("Binary files ") for x in p)]
    for name in untracked_files(root, runner):
        path = root / name
        if any(Path(name).match(pattern) for pattern in EXCLUDED) or not path.is_file():
            continue
        data = path.read_bytes()
        if data and b"\0" not in data:
            body = data.decode("utf-8", errors="replace").splitlines()
            head = [f"diff --git a/{name} b/{name}", "new file", f"+++ b/{name}"]
            sections.append("\n".join([*head, *(f"+{line}" for line in body)]))
    return sections


def chunk(sections: list[str], limit: int) -> list[str]:
    """Packt Datei-Diffs in Blöcke ≤ `limit`; zu große Dateien werden zeilenweise geteilt."""
    pieces: list[str] = []
    for section in sections:
        if len(section) <= limit:
            pieces.append(section)
            continue
        lines = section.splitlines()
        head = f"{lines[0][:200]} (continued)"
        current = ""
        for line in lines:
            line = line[: limit // 2]
            if current and len(current) + len(line) + 1 > limit:
                pieces.append(current)
                current = head
            current = f"{current}\n{line}" if current else line
        pieces.append(current)
    blocks: list[str] = []
    for piece in pieces:
        if blocks and len(blocks[-1]) + len(piece) + 1 <= limit:
            blocks[-1] += "\n" + piece
        else:
            blocks.append(piece)
    return blocks


def _merge(results: list[LocalReviewResult], note: str) -> LocalReviewResult:
    findings = list(dict.fromkeys(f for r in results for f in r.findings))
    hidden = len(findings) - MAX_FINDINGS
    if hidden > 0:
        findings = [*findings[:MAX_FINDINGS], f"… +{hidden} weitere Funde"]
    summary = " ".join(r.summary for r in results if r.summary)
    return LocalReviewResult(
        verdict="ISSUES" if findings else "PASS",
        findings=findings,
        summary=(summary[: 600 - len(note)] + note).strip(),
    )


def review_local(
    cfg: HeimdallConfig,
    *,
    base: str | None = None,
    transport: Transport = http_post_json,
    fetch: Fetch | None = None,
) -> LocalReviewResult:
    """Wirft ValueError, wenn kein Review möglich ist – nie ein stilles PASS."""
    model = cfg.ollama.review_model
    with open_session(cfg) as s:
        mode = get_mode(s.con)
        phase = current_phase(cfg.state_path, s.state.phase())
    sections = collect_diff(cfg.root, base or cfg.gate.diff_base)
    if not sections:
        return LocalReviewResult(verdict="PASS", findings=[], summary="Keine Änderungen im Diff")
    installed = None if mode == "cloud_only" else installed_models(cfg.ollama, fetch)
    require_local(cfg.ollama, mode, "review_model", installed)

    criteria = plan.acceptance(plan.read(cfg.root), phase)
    intro = f"# Phase\n{phase or 'unknown'}\n\n# Acceptance criteria\n"
    intro += "\n".join(f"- {c}" for c in criteria) or "- (none found, review for defects only)"
    intro += "\n\n# Diff\n"
    room = prompt_budget_chars(cfg.ollama, cfg.ollama.review_max_tokens)
    limit = room - len(SYSTEM_PROMPT) - len(intro)
    if limit < 1000:
        raise ValueError("Akzeptanzkriterien zu lang für ollama.num_ctx")

    usage = Usage()
    results: list[LocalReviewResult] = []
    blocks = chunk(sections, limit)
    for number, block in enumerate(blocks, 1):
        try:
            result, used = generate(
                cfg.ollama,
                model,
                SYSTEM_PROMPT,
                intro + block,
                LocalReviewResult,
                cfg.ollama.review_max_tokens,
                transport,
            )
            usage = usage.plus(used)
        except InvalidAnswer as exc:  # ungeprüfter Teil darf nie als PASS durchgehen
            finding = f"Diff-Teil {number}/{len(blocks)} nicht geprüft: {exc}"
            result = LocalReviewResult(verdict="ISSUES", findings=[finding], summary="")
        except OllamaUnavailable as exc:
            raise ValueError(str(exc)) from exc
        results.append(result)

    note = "" if criteria else " (keine Akzeptanzkriterien in PLAN.md gefunden)"
    merged = _merge(results, note)
    with open_session(cfg) as s:
        Telemetry(s.con).record_local_run("review", model, merged.verdict, len(blocks), usage)
    return merged


def format_review(r: LocalReviewResult) -> str:
    return "\n".join([r.verdict, *(f"- {f}" for f in r.findings), r.summary]).rstrip()
