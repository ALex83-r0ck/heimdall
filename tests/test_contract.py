from pathlib import Path

import pytest

from heimdall.cli import main
from heimdall.config import BudgetConfig
from heimdall.contract import check

VALID = """STATUS: done
FILES: src/a.py, src/b.py
DELTA:
- Parser ergänzt
- Tests grün
BLOCKER: -"""


def test_valid_report_passes_unchanged_shape() -> None:
    r = check(VALID)
    assert r.valid and r.status == "done" and r.files == ["src/a.py", "src/b.py"]
    assert r.delta == ["Parser ergänzt", "Tests grün"] and not r.truncated
    assert r.text.startswith("STATUS: done\nFILES: src/a.py, src/b.py\nDELTA:\n- Parser")


def test_markdown_bold_fields_and_preamble() -> None:
    text = (
        "Hier mein Bericht:\n**STATUS:** blocked\n**FILES:** none\n"
        "**DELTA:** Port belegt\n**BLOCKER:** Docker fehlt"
    )
    r = check(text)
    assert r.valid and r.status == "blocked" and r.files == [] and r.blocker == "Docker fehlt"
    assert r.warnings and "BLOCKER: Docker fehlt" in r.text


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("FILES: a\nDELTA:\n- x", "STATUS fehlt"),
        ("STATUS: fertig\nFILES: a\nDELTA:\n- x", "STATUS ungültig"),
        ("STATUS: done\nDELTA:\n- x", "FILES fehlt"),
        ("STATUS: done\nFILES: a\nDELTA:", "DELTA"),
        ("STATUS: blocked\nFILES: a\nDELTA:\n- x\nBLOCKER: -", "BLOCKER fehlt"),
    ],
)
def test_contract_violations(text: str, error: str) -> None:
    r = check(text)
    assert not r.valid and any(error in e for e in r.errors)
    assert r.text.startswith("[heimdall: Sub-Agent-Vertrag verletzt")


def test_overlong_valid_report_truncated_deterministically() -> None:
    text = "STATUS: done\nFILES: a.py\nDELTA:\n" + "\n".join(f"- {'x' * 600} {i}" for i in range(7))
    cfg = BudgetConfig(subagent_max_chars=1200)
    r1, r2 = check(text, cfg), check(text, cfg)
    assert r1 == r2 and r1.valid and r1.truncated
    assert len(r1.text) <= 1200 and len(r1.delta) == 4
    assert r1.text.startswith("STATUS: done\nFILES: a.py\nDELTA:\n- ")


def test_overlong_invalid_report_capped_and_marked() -> None:
    r = check("bla " * 2000)
    assert not r.valid and r.truncated and len(r.text) <= 1200
    assert r.text.endswith("…[gekürzt]")


def test_check_handoff_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.heimdall.budget]\nsubagent_max_chars = 300\n")
    good, bad = tmp_path / "good.txt", tmp_path / "bad.txt"
    good.write_text(VALID, encoding="utf-8")
    bad.write_text("Ich habe viel gemacht. " * 50, encoding="utf-8")
    assert main(["--root", str(tmp_path), "check-handoff", str(good)]) == 0
    assert main(["--root", str(tmp_path), "check-handoff", str(bad)]) == 2
    out = capsys.readouterr().out
    assert "Vertrag verletzt" in out and len(out.strip().splitlines()[-1]) <= 300
