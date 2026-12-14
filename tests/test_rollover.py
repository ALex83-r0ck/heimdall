import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import duckdb
import pytest

from heimdall.cli import main
from heimdall.config import CacheConfig
from heimdall.rollover import build_handoff, section, write_handoff
from heimdall.state import StateStore

STATE = """# STATE

## Aktuelle Phase
Phase 4 – Governance

## Abgeschlossen
- Phase 1
- Phase 2

## Nächster Schritt
Rollover testen.
"""


def _git(files: list[str]):  # type: ignore[no-untyped-def]
    def runner(cmd: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        out = "".join(f"?? {f}\n" for f in files)
        return subprocess.CompletedProcess(list(cmd), 0, out, "")

    return runner


def test_section_parsing() -> None:
    assert section(STATE, "Aktuelle Phase") == ["Phase 4 – Governance"]
    assert section(STATE, "Abgeschlossen") == ["- Phase 1", "- Phase 2"]
    assert section(STATE, "Fehlt") == []


def test_handoff_contains_all_sections(
    con: duckdb.DuckDBPyConnection, state: StateStore, tmp_path: Path
) -> None:
    path = tmp_path / "STATE.md"
    path.write_text(STATE, encoding="utf-8")
    state.add_step("LoopGuard gebaut")
    state.add_blocker("Ollama-Modell fehlt")
    con.execute(
        "INSERT INTO gate_events (ts, origin, verdict, changed_lines)"
        " VALUES (TIMESTAMP '2026-12-14 11:00', 'gate', 'REVIEW_READY', 42)"
    )
    out = tmp_path / ".heimdall" / "handoff.md"
    text = write_handoff(con, state, path, out, tmp_path, CacheConfig(), runner=_git(["src/x.py"]))
    assert out.read_text(encoding="utf-8") == text and len(text) <= 2500
    for needle in (
        "Phase 4 – Governance",
        "- Phase 2",
        "LoopGuard gebaut",
        "src/x.py",
        "Ollama-Modell fehlt",
        "REVIEW_READY (changed_lines=42",
        "Rollover testen.",
        "## Budget",
    ):
        assert needle in text
    state_text = path.read_text(encoding="utf-8")
    assert state_text.startswith(STATE.rstrip("\n")) and "Rollover → handoff.md" in state_text


def test_huge_state_stays_under_limit() -> None:
    many = [f"Schritt {i} " + "x" * 150 for i in range(200)]
    text = build_handoff(
        goal="g" * 1000,
        done=many,
        files=[f"src/f{i}.py" for i in range(500)],
        blockers=many,
        last_gate=None,
        budget=["- Ampel: GRÜN"],
        next_step="n" * 1000,
        max_chars=2500,
    )
    assert len(text) <= 2500 and "## Nächster Schritt" in text
    assert text == build_handoff(  # deterministisch
        goal="g" * 1000,
        done=many,
        files=[f"src/f{i}.py" for i in range(500)],
        blockers=many,
        last_gate=None,
        budget=["- Ampel: GRÜN"],
        next_step="n" * 1000,
        max_chars=2500,
    )


def test_rollover_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "STATE.md").write_text(STATE, encoding="utf-8")
    assert main(["--root", str(tmp_path), "--json", "rollover", "--next", "Weiter mit X"]) == 0
    info = json.loads(capsys.readouterr().out)
    handoff = Path(info["path"]).read_text(encoding="utf-8")
    assert info["chars"] <= 2500 and "Weiter mit X" in handoff
    assert main(["--root", str(tmp_path), "rollover", "--check"]) == 0  # noch kein Transkript
