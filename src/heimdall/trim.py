"""Ingress-Trimmer: Kopf + Fehlerkern + Ende, deterministisch."""

import re

from heimdall.config import TrimConfig
from heimdall.models import TrimResult

ERROR_RE = re.compile(
    r"Traceback \(most recent call last\)"
    r"|\b[A-Z]\w*(?:Error|Exception)\b"
    r"|^E\s{2,}"
    r"|^(?:FAILED|ERROR)\b"
    r"|\b(?:error|fatal|panic)(?:\[\w+\])?:"
    r"|:\d+:\d+: [A-Z]+\d+\b"
)


def error_signature(text: str) -> str:
    """Letzte Fehlerzeile (stabiler als Zusammenfassungen mit Laufzeiten), sonst erste Zeile."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = [line for line in lines if ERROR_RE.search(line)]
    return (errors[-1] if errors else lines[0] if lines else "")[:300]


def _gap(count: int) -> str:
    return f"... [{count} Zeilen gekürzt] ..."


def _render(lines: list[str], keep: set[int]) -> list[str]:
    out: list[str] = []
    prev = -1
    for i in sorted(keep):
        if i - prev > 1:
            out.append(_gap(i - prev - 1))
        out.append(lines[i])
        prev = i
    if prev < len(lines) - 1:
        out.append(_gap(len(lines) - 1 - prev))
    return out


def _clip(line: str, limit: int) -> str:
    return line if len(line) <= limit else line[: limit - 1] + "…"


def trim(text: str, cfg: TrimConfig | None = None) -> TrimResult:
    cfg = cfg or TrimConfig()
    lines = [_clip(line, cfg.max_line_chars) for line in text.splitlines()]
    n = len(lines)
    if n <= cfg.max_lines:
        out = "\n".join(lines)
        return TrimResult(
            text=out, original_lines=n, kept_lines=n, trimmed=out != text.rstrip("\n")
        )

    keep = set(range(cfg.head)) | set(range(n - cfg.tail, n))
    errors = [i for i in range(cfg.head, n - cfg.tail) if ERROR_RE.search(lines[i])]
    # Spätere Fehler zuerst: die finale Exception ist meist die relevante.
    for i in reversed(errors):
        window = set(range(max(0, i - cfg.context), min(n, i + cfg.context + 1)))
        for candidate in (keep | window, keep | {i}):
            if len(_render(lines, candidate)) <= cfg.max_lines:
                keep = candidate
                break
        else:
            break

    out_lines = _render(lines, keep)
    return TrimResult(
        text="\n".join(out_lines), original_lines=n, kept_lines=len(keep), trimmed=True
    )
