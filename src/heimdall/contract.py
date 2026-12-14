"""Sub-Agent-Vertrag: STATUS / FILES / DELTA / BLOCKER, deterministisch gekürzt."""

import re
from typing import Literal, cast

from heimdall.config import BudgetConfig
from heimdall.models import HandoffCheck

FIELDS = ("STATUS", "FILES", "DELTA", "BLOCKER")
Status = Literal["done", "blocked"]
_FIELD = re.compile(
    r"^\s*(?:[-*]\s*)?[*_`]*\s*(STATUS|FILES|DELTA|BLOCKER)\s*[*_`]*\s*:\s*[*_`]*\s*(.*)$",
    re.IGNORECASE,
)
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_EMPTY = {"", "-", "–", "none", "keine", "n/a", "na", "null", "—"}
_MARK = " …[gekürzt]"


def parse(text: str) -> tuple[dict[str, list[str]], list[str]]:
    """Feldinhalte (Zeilen je Feld) und Text außerhalb der Felder."""
    fields: dict[str, list[str]] = {}
    outside: list[str] = []
    current: str | None = None
    for line in text.splitlines():
        match = _FIELD.match(line)
        if match:
            current = match.group(1).upper()
            fields.setdefault(current, [])
            if match.group(2).strip():
                fields[current].append(match.group(2).strip())
        elif line.strip():
            (fields[current] if current else outside).append(line.strip())
    return fields, outside


def _items(lines: list[str], split_commas: bool) -> list[str]:
    out: list[str] = []
    for line in lines:
        line = _BULLET.sub("", line).strip()
        parts = line.split(",") if split_commas else [line]
        out += [p.strip().strip("`") for p in parts if p.strip().strip("`").lower() not in _EMPTY]
    return out


def _render(status: str, files: list[str], delta: list[str], blocker: str) -> str:
    lines = [f"STATUS: {status}", f"FILES: {', '.join(files) or '-'}", "DELTA:"]
    lines += [f"- {d}" for d in delta]
    if status == "blocked":
        lines.append(f"BLOCKER: {blocker}")
    return "\n".join(lines)


def check(text: str, cfg: BudgetConfig | None = None) -> HandoffCheck:
    cfg = cfg or BudgetConfig()
    limit = cfg.subagent_max_chars
    fields, outside = parse(text)
    errors: list[str] = []
    warnings: list[str] = []

    raw_status = " ".join(fields.get("STATUS", [])).strip().lower()
    status_word = raw_status.split()[0].strip("*_`.") if raw_status else ""
    status = status_word if status_word in ("done", "blocked") else None
    if "STATUS" not in fields:
        errors.append("STATUS fehlt")
    elif status is None:
        errors.append(f"STATUS ungültig ({raw_status[:30]!r}), erwartet done|blocked")
    if "FILES" not in fields:
        errors.append("FILES fehlt")
    files = _items(fields.get("FILES", []), split_commas=True)
    delta = _items(fields.get("DELTA", []), split_commas=False)
    if not delta:
        errors.append("DELTA fehlt oder ist leer")
    blocker = " ".join(_items(fields.get("BLOCKER", []), split_commas=False))
    if status == "blocked" and not blocker:
        errors.append("BLOCKER fehlt bei STATUS blocked")
    if outside:
        warnings.append(f"{len(outside)} Zeile(n) außerhalb der Felder verworfen")
    cut = len(text) > limit
    if len(delta) > cfg.subagent_max_delta:
        cut = True
        warnings.append(f"DELTA auf {cfg.subagent_max_delta} Punkte gekürzt")
        delta = delta[: cfg.subagent_max_delta]
    if len(files) > 20:
        files = [*files[:20], f"+{len(files) - 20} weitere"]

    valid = not errors
    if status is not None and valid:
        out = _render(status, files, delta, blocker)
        width = 240
        while len(out) > limit and width > 40:  # Punkte gleichmäßig kürzen
            width -= 20
            short = [d if len(d) <= width else d[: width - len(_MARK)] + _MARK for d in delta]
            out = _render(status, files, short, blocker[:width])
    else:
        out = f"[heimdall: Sub-Agent-Vertrag verletzt – {'; '.join(errors)}]\n{text.strip()}"
    if len(out) > limit:
        out = out[: limit - len(_MARK)].rstrip() + _MARK
    return HandoffCheck(
        valid=valid,
        status=cast(Status | None, status),
        files=files,
        delta=delta,
        blocker=blocker,
        errors=errors,
        warnings=warnings,
        truncated=cut,
        original_chars=len(text),
        text=out,
    )
