"""PLAN.md: gelockter Plan (Stack, Gate-Befehle, Phasen) und toleranter Leser."""

import hashlib
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

PLAN_NAME = "PLAN.md"
LockState = Literal["fehlt", "offen", "gelockt", "verändert"]

_MARKER = re.compile(r"^<!-- heimdall:plan:locked sha256=([0-9a-f]{16}) -->\n", re.MULTILINE)
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_PHASE_NO = re.compile(r"\bphase\s+(\d+)\b", re.IGNORECASE)


class PlanPhase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, description="Kurzer Phasenname ohne 'Phase N'")
    goal: str = ""
    packages: list[str] = Field(default=[], description="Arbeitspakete")
    acceptance: list[str] = Field(min_length=1, description="Prüfbare Akzeptanzkriterien")


class PlanSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1, description="Projektziel in 1–3 Sätzen")
    stack: list[str] = Field(min_length=1, description="Verbindlicher Tech-Stack")
    gate_commands: list[str] = Field(
        min_length=1,
        description="Gate-Befehle zur Dokumentation, z. B. 'uv run pytest';"
        " ausgeführt wird nur, was in [tool.heimdall.gate] steht",
    )
    phases: list[PlanPhase] = Field(min_length=1)


def _line(text: str) -> str:
    return " ".join(text.split())


def _digest(body: str) -> str:
    return hashlib.sha256(body.strip().encode()).hexdigest()[:16]


def render(spec: PlanSpec, first_phase: int = 1) -> str:
    def bullets(items: list[str]) -> list[str]:
        return [f"- {_line(i)}" for i in items if i.strip()]

    lines = ["## Ziel", _line(spec.goal), "", "## Tech-Stack (verbindlich)", *bullets(spec.stack)]
    lines += ["", "## Gate-Befehle", *bullets([f"`{_line(c)}`" for c in spec.gate_commands])]
    for number, phase in enumerate(spec.phases, first_phase):
        lines += ["", f"## Phase {number} – {_line(phase.name)}"]
        if phase.goal:
            lines += [_line(phase.goal)]
        if phase.packages:
            lines += ["", "### Arbeitspakete", *bullets(phase.packages)]
        lines += ["", "### Akzeptanzkriterien", *bullets(phase.acceptance)]
    body = "\n".join(lines) + "\n"
    return f"# PLAN\n<!-- heimdall:plan:locked sha256={_digest(body)} -->\n\n{body}"


def read(root: Path) -> str:
    path = root / PLAN_NAME
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def lock_state(text: str) -> LockState:
    if not text:
        return "fehlt"
    match = _MARKER.search(text)
    if not match:
        return "offen"
    return "gelockt" if _digest(text[match.end() :]) == match.group(1) else "verändert"


def lock(root: Path, spec: PlanSpec, *, force: bool = False, first_phase: int = 1) -> Path:
    """Schreibt PLAN.md gelockt; ein vorhandener Plan wird nur mit `force` ersetzt (+ .bak)."""
    path = root / PLAN_NAME
    if path.is_file():
        if not force:
            raise ValueError(
                f"{PLAN_NAME} existiert bereits ({lock_state(read(root))});"
                " nur mit force=true ersetzen"
            )
        path.with_name(PLAN_NAME + ".bak").write_bytes(path.read_bytes())
    path.write_bytes(render(spec, first_phase).encode("utf-8"))
    return path


# --- Leser (auch für handgeschriebene Pläne) --------------------------------------------


def _sections(text: str) -> list[tuple[str, str]]:
    """(Überschrift, Rumpf bis zur nächsten gleich- oder höherrangigen Überschrift)."""
    heads = list(_HEADING.finditer(text))
    out = []
    for i, head in enumerate(heads):
        level = len(head.group(1))
        end = next((h.start() for h in heads[i + 1 :] if len(h.group(1)) <= level), len(text))
        out.append((head.group(2), text[head.end() : end]))
    return out


def _items(body: str) -> list[str]:
    """Aufzählungspunkte; eingerückte Folgezeilen gehören zum vorherigen Punkt."""
    items: list[str] = []
    for line in body.splitlines():
        if line.startswith("#"):
            break
        if _BULLET.match(line):
            items.append(_BULLET.sub("", line).strip())
        elif line.strip() and items and line[0] in " \t":
            items[-1] += " " + line.strip()
    return items


def stack(text: str) -> list[str]:
    for title, body in _sections(text):
        if re.search(r"\bstack\b", title, re.IGNORECASE) and (items := _items(body)):
            return items
    return []


def phase_number(label: str | None) -> int | None:
    match = _PHASE_NO.search(label or "")
    return int(match.group(1)) if match else None


def acceptance(text: str, phase: str | None) -> list[str]:
    """Akzeptanzkriterien der Phase `phase` (z. B. 'Phase 6 – Budget'); [] wenn nicht gefunden."""
    number = phase_number(phase)
    if number is None:
        return []
    for title, body in _sections(text):
        if phase_number(title) != number:
            continue
        for sub_title, sub_body in [(title, body), *_sections(body)]:
            if "akzeptanzkriterien" in sub_title.lower() and (items := _items(sub_body)):
                return items
    return []


def confirm(root: Path) -> Path:
    """Bestätigt die aktuelle PLAN.md (z. B. nach einer neuen Phase) und lockt sie neu."""
    path = root / PLAN_NAME
    text = read(root)
    if not text:
        raise ValueError(f"{PLAN_NAME} fehlt")
    match = _MARKER.search(text)
    if match:
        head, body = text[: match.start()], text[match.end() :]
    else:
        first, _, body = text.partition("\n")
        head = first + "\n"
    marker = f"<!-- heimdall:plan:locked sha256={_digest(body)} -->\n"
    path.write_bytes((head + marker + body).encode("utf-8"))
    return path
