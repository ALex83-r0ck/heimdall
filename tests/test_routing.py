import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from heimdall import plan
from heimdall.cli import main
from heimdall.config import OllamaConfig
from heimdall.hooks import user_prompt_submit
from heimdall.models import BudgetLevel, RoutingMode
from heimdall.routing import decide, get_mode, installed_models, pull_missing, role_status, set_mode
from heimdall.state import StateStore
from tests.fakes import CODER, offline, tags

CFG = OllamaConfig(model="qwen2.5:3b")


@pytest.mark.parametrize(
    ("mode", "level", "installed", "target"),
    [
        ("hybrid_auto", "green", {CODER}, "cloud"),
        ("hybrid_auto", "yellow", {CODER}, "local"),
        ("hybrid_auto", "red", {CODER}, "local"),
        ("hybrid_auto", "red", set(), "cloud"),
        ("hybrid_auto", "red", None, "cloud"),
        ("cloud_only", "red", {CODER}, "cloud"),
        ("local_only", "green", {CODER}, "local"),
        ("local_only", "green", set(), "unavailable"),
    ],
)
def test_decide(
    mode: RoutingMode, level: BudgetLevel, installed: set[str] | None, target: str
) -> None:
    assert decide(mode, level, role_status(CFG, installed)).target == target


def test_mode_is_persisted_and_validated(con: duckdb.DuckDBPyConnection) -> None:
    assert get_mode(con) == "hybrid_auto"
    set_mode(con, "local_only")
    assert get_mode(con) == "local_only"
    with pytest.raises(ValueError, match="routing_mode"):
        set_mode(con, "egal")


def test_fast_model_prefers_new_key_and_rejects_cloud_models() -> None:
    assert CFG.fast == "qwen2.5:3b"
    assert OllamaConfig(model="alt", fast_model="neu").fast == "neu"
    with pytest.raises(ValueError, match="Cloud-Modelle"):
        OllamaConfig(coder_model="qwen3-coder:480b-cloud")


def test_pull_only_missing_and_deduplicated() -> None:
    roles = role_status(CFG, installed_models(CFG, tags("qwen2.5:3b")))
    calls: list[str] = []

    def puller(url: str, payload: dict[str, Any], timeout: float, on_line: Any) -> None:
        assert url.endswith("/api/pull")
        calls.append(payload["model"])
        on_line({"status": "pulling", "total": 100, "completed": 55})
        on_line({"status": "success"})

    seen: list[str] = []
    assert pull_missing(CFG, roles, seen.append, puller) == [CODER]
    assert calls == [CODER] and f"{CODER}: pulling 50%" in seen


@pytest.mark.parametrize("line", [{"error": "not found"}, {"status": "pulling"}])
def test_failed_pull_raises(line: dict[str, Any]) -> None:
    roles = role_status(CFG, set())
    with pytest.raises(ValueError, match="Pull von"):
        pull_missing(CFG, roles, puller=lambda u, p, t, on_line: on_line(line))


def test_models_offline() -> None:
    roles = role_status(CFG, installed_models(CFG, offline))
    assert {r.status for r in roles} == {"OFFLINE"}


def test_offline_trips_circuit_until_cooldown(tmp_path: Path) -> None:
    circuit = tmp_path / "ollama.offline"
    assert installed_models(CFG, offline, circuit) is None and circuit.exists()
    assert installed_models(CFG, tags(CODER), circuit) is None  # ohne Anfrage übersprungen
    circuit.unlink()
    assert installed_models(CFG, tags(CODER), circuit) == {CODER}


def test_prompt_hook_announces_local_routing(state: StateStore) -> None:
    budget = state.snapshot().budget
    route = decide("local_only", "green", role_status(CFG, {CODER}))
    out = json.loads(user_prompt_submit(None, budget, route).stdout)
    assert "heimdall delegate" in out["hookSpecificOutput"]["additionalContext"]


def test_cli_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = ["--root", str(tmp_path), "--json", "mode"]
    assert main([*root, "cloud_only"]) == 0
    assert main(root) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"routing_mode": "cloud_only"}


# --- PLAN.md ----------------------------------------------------------------------------


def _spec() -> plan.PlanSpec:
    phases = [plan.PlanPhase(name=n, acceptance=[f"{n} ok\n## kein Titel"]) for n in ("A", "B")]
    return plan.PlanSpec(
        goal="Ziel", stack=["Python 3.13", "DuckDB"], gate_commands=["uv run pytest"], phases=phases
    )


def test_plan_lock_roundtrip_and_tamper_detection(tmp_path: Path) -> None:
    path = plan.lock(tmp_path, _spec())
    text = plan.read(tmp_path)
    assert plan.lock_state(text) == "gelockt"
    assert plan.stack(text) == ["Python 3.13", "DuckDB"]
    assert plan.acceptance(text, "Phase 2 – B") == ["B ok ## kein Titel"]
    with pytest.raises(ValueError, match="existiert bereits"):
        plan.lock(tmp_path, _spec())
    path.write_text(text.replace("DuckDB", "Postgres"), encoding="utf-8")
    assert plan.lock_state(plan.read(tmp_path)) == "verändert"
    plan.lock(tmp_path, _spec(), force=True)
    assert "Postgres" in (tmp_path / "PLAN.md.bak").read_text(encoding="utf-8")


def test_plan_reader_accepts_handwritten_files() -> None:
    text = (
        "# Plan\n## Verbindlicher Tech-Stack\n- Rust\n"
        "## PHASE 6: Budget\n### Akzeptanzkriterien Phase 6\n- eins\n  Fortsetzung\n- [x] zwei\n"
        "## PHASE 7: GUI\n### Akzeptanzkriterien\n- drei\n"
    )
    assert plan.lock_state(text) == "offen" and plan.stack(text) == ["Rust"]
    assert plan.acceptance(text, "Phase 6") == ["eins Fortsetzung", "zwei"]
    assert plan.acceptance(text, "Phase 9") == [] == plan.acceptance(text, None)
