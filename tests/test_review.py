from pathlib import Path
from typing import Any

import pytest

from heimdall import plan
from heimdall.config import HeimdallConfig
from heimdall.models import LocalReviewResult
from heimdall.review import chunk, collect_diff, review_local
from heimdall.service import open_session
from tests.fakes import CODER, FakeOllama, make_project, offline, tags

PASS = {"verdict": "PASS", "findings": [], "summary": "fine"}


@pytest.fixture
def cfg(tmp_path: Path) -> HeimdallConfig:
    cfg = make_project(tmp_path)
    phases = [
        plan.PlanPhase(name="Eins", acceptance=["add sums"]),
        plan.PlanPhase(name="Zwei", acceptance=["sub works"]),
    ]
    spec = plan.PlanSpec(goal="Calc", stack=["Python"], gate_commands=["pytest"], phases=phases)
    plan.lock(tmp_path, spec)
    with open_session(cfg) as s:
        s.state.set_phase("Phase 2 – Zwei")
    return cfg


def _review(cfg: HeimdallConfig, llm: Any, **kw: Any) -> LocalReviewResult:
    return review_local(cfg, transport=llm, fetch=kw.pop("fetch", tags(CODER)), **kw)


def test_diff_contains_untracked_but_no_lockfiles_or_binaries(cfg: HeimdallConfig) -> None:
    (cfg.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (cfg.root / "neu.py").write_text("y = 1\n")
    (cfg.root / "uv.lock").write_text("geheimlock\n")
    (cfg.root / "bild.png").write_bytes(b"\0\1")
    text = "\n".join(collect_diff(cfg.root, "HEAD"))
    assert "+    return a + b" in text and "+y = 1" in text
    assert "geheimlock" not in text and "bild.png" not in text


def test_review_sends_criteria_of_current_phase(cfg: HeimdallConfig) -> None:
    llm = FakeOllama(PASS)
    assert _review(cfg, llm).verdict == "PASS"
    prompt = llm.payloads[0]["prompt"]
    assert "sub works" in prompt and "- add sums" not in prompt.split("# Diff")[0]


def test_any_chunk_with_findings_makes_issues(cfg: HeimdallConfig) -> None:
    for name in ("a.py", "b.py"):
        (cfg.root / name).write_text("value = 1234567890\n" * 700)
    llm = FakeOllama(PASS, {"verdict": "ISSUES", "findings": ["b.py:1 - bug"], "summary": ""}, PASS)
    res = _review(cfg, llm)
    assert len(llm.payloads) >= 2
    assert res.verdict == "ISSUES" and res.findings == ["b.py:1 - bug"]


def test_unusable_answer_is_never_a_silent_pass(cfg: HeimdallConfig) -> None:
    res = _review(cfg, FakeOllama("???"))
    assert res.verdict == "ISSUES" and "nicht geprüft" in res.findings[0]
    with pytest.raises(ValueError, match="nicht erreichbar"):
        _review(cfg, FakeOllama(PASS), fetch=offline)
    with pytest.raises(ValueError, match="Ollama"):
        _review(cfg, FakeOllama(TimeoutError("x")))


def test_contradictory_verdicts_count_as_issues() -> None:
    both = LocalReviewResult.model_validate({"verdict": "PASS", "findings": ["x"], "summary": ""})
    assert both.verdict == "ISSUES"
    empty = LocalReviewResult.model_validate({"verdict": "ISSUES", "findings": [], "summary": "s"})
    assert empty.findings == ["s"]


def test_no_defect_phrases_are_dropped_but_real_findings_stay() -> None:
    def verdict(finding: str) -> str:
        data = {"verdict": "PASS", "findings": [finding], "summary": ""}
        return LocalReviewResult.model_validate(data).verdict

    assert verdict("No defects found in the provided diff.") == "PASS"
    assert verdict("None") == "PASS"
    for real in ("No bounds check in a.py:3", "No error handling", "a.py:1 - no issues: wrong"):
        assert verdict(real) == "ISSUES"


def test_base_cannot_inject_git_options(cfg: HeimdallConfig) -> None:
    with pytest.raises(ValueError, match="Git-Referenz"):
        collect_diff(cfg.root, "--output=/tmp/x")


def test_chunk_keeps_every_line_within_limit() -> None:
    big = "diff --git a/x b/x\n" + "\n".join(f"+line {i}" for i in range(500))
    blocks = chunk(["diff --git a/y b/y\n+1", big], 1000)
    assert all(len(b) <= 1000 for b in blocks)
    joined = "\n".join(blocks)
    assert all(f"+line {i}" in joined.splitlines() for i in range(500))
