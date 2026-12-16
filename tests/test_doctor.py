import json
from pathlib import Path
from typing import Any

import pytest

from heimdall import doctor
from heimdall.cli import main
from heimdall.config import HeimdallConfig
from heimdall.doctor import Level
from heimdall.initconfig import Fetch
from heimdall.installer import install

MODEL = "qwen2.5-coder:3b"


def _tags(*names: str) -> Fetch:
    def fetch(url: str, timeout: float) -> dict[str, Any]:
        assert url.endswith("/api/tags")
        return {"models": [{"name": n} for n in names]}

    return fetch


def _offline(url: str, timeout: float) -> dict[str, Any]:
    raise ConnectionRefusedError("nope")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    return tmp_path


def _levels(report: doctor.DoctorReport) -> dict[str, Level]:
    return {f.check: f.level for f in report.findings}


def test_fresh_install_is_all_ok(project: Path) -> None:
    install(HeimdallConfig(root=project))
    report = doctor.run(project, _tags(MODEL, "llama3:8b"), home=project)
    assert report.ok, doctor.format_report(report)


def test_uninstalled_project_warns_with_fixes(project: Path) -> None:
    report = doctor.run(project, _tags(MODEL), home=project)
    levels = _levels(report)
    assert not report.ok
    assert levels["hooks"] is Level.WARN
    assert levels["db"] is levels["state"] is levels["budget"] is Level.OK  # globaler Modus
    assert all(f.fix for f in report.findings if f.level is Level.WARN)


def test_missing_model_suggests_pull_and_local_alternatives(project: Path) -> None:
    f = doctor.check_ollama(HeimdallConfig(root=project), _tags("qwen2.5:3b"))
    assert f.level is Level.WARN and f.fix is not None
    assert f"ollama pull {MODEL}" in f.fix and "qwen2.5:3b" in f.fix


def test_model_without_tag_matches_latest(project: Path) -> None:
    cfg = HeimdallConfig.model_validate({"root": project, "ollama": {"model": "llama3"}})
    assert doctor.check_ollama(cfg, _tags("llama3:latest")).level is Level.OK


def test_ollama_offline_and_disabled(project: Path) -> None:
    assert doctor.check_ollama(HeimdallConfig(root=project), _offline).level is Level.WARN
    off = HeimdallConfig.model_validate({"root": project, "ollama": {"enabled": False}})
    assert doctor.check_ollama(off, _offline).level is Level.OK


def test_partial_hooks_are_reported(project: Path) -> None:
    settings = project / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    hook = {"hooks": [{"type": "command", "command": "uv run heimdall hook stop"}]}
    settings.write_text(json.dumps({"hooks": {"Stop": [hook]}}), encoding="utf-8")
    f = doctor.check_hooks(project, home=project)
    assert f.level is Level.WARN and "UserPromptSubmit" in f.message and "Stop" not in f.message

    settings.write_text("{kaputt", encoding="utf-8")
    assert "ungültiges JSON" in doctor.check_hooks(project, home=project).message


def test_invalid_config_is_a_finding_not_a_crash(project: Path) -> None:
    local = project / ".heimdall" / "config.toml"
    local.parent.mkdir()
    local.write_text('[ollama]\nendpoint = "http://example.com:11434"\n', encoding="utf-8")
    report = doctor.run(project, _tags(MODEL), home=project)
    assert _levels(report)["config"] is Level.WARN

    local.write_text("das ist [kein toml", encoding="utf-8")
    assert _levels(doctor.run(project, _tags(MODEL), home=project))["config"] is Level.WARN


def test_broken_state_markers(project: Path) -> None:
    install(HeimdallConfig(root=project))
    state = project / "STATE.md"
    state.write_text(
        state.read_text(encoding="utf-8").replace("<!-- heimdall:end -->", ""), encoding="utf-8"
    )
    f = doctor.check_state(HeimdallConfig(root=project))
    assert f.level is Level.WARN and "beschädigt" in f.message


def test_cli_json_output(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--root", str(project), "--json", "doctor"])
    data = json.loads(capsys.readouterr().out)
    assert code == 1 and data["ok"] is False
    assert {f["check"] for f in data["findings"]} == {
        "config",
        "ollama",
        "hooks",
        "plugin",
        "db",
        "budget",
        "state",
    }
    assert all(f["level"] in ("OK", "WARN") for f in data["findings"])


def test_plugin_hooks_ok_and_duplicates_warn(project: Path, tmp_path_factory: Any) -> None:
    home = tmp_path_factory.mktemp("home")
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"heimdall@heimdall": True}}), encoding="utf-8"
    )
    f = doctor.check_hooks(project, home=home)
    assert f.level is Level.OK and "Plugin" in f.message

    install(HeimdallConfig(root=project))
    dup = doctor.check_hooks(project, home=home)
    assert dup.level is Level.WARN and "doppelt" in dup.message


def test_db_check_is_read_only_and_reports_missing_tables(project: Path) -> None:
    import duckdb

    db = project / ".heimdall" / "heimdall.duckdb"
    db.parent.mkdir()
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE loop_events (id INTEGER)")
    con.close()
    f = doctor.check_db(HeimdallConfig(root=project))
    assert f.level is Level.WARN and "booked_messages" in f.message
    con = duckdb.connect(str(db), read_only=True)
    tables = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    con.close()
    assert tables == {"loop_events"}  # doctor hat nichts angelegt


def _plugin(home: Path, folder: str, version: str) -> None:
    path = home / ".claude" / "plugins" / folder / ".claude-plugin" / "plugin.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"name": "heimdall", "version": version}), encoding="utf-8")


def test_plugin_version(tmp_path: Path) -> None:
    assert doctor.check_plugin_version(tmp_path, "1.5.0").level is Level.OK  # kein Plugin
    _plugin(tmp_path, "cache/heimdall/heimdall/1.3.0", "1.3.0")
    old = doctor.check_plugin_version(tmp_path, "1.5.0")
    assert old.level is Level.WARN and "1.3.0" in old.message and "/plugin" in (old.fix or "")
    _plugin(tmp_path, "cache/heimdall/heimdall/1.10.0", "1.10.0")
    assert doctor.check_plugin_version(tmp_path, "1.5.0").level is Level.OK  # numerisch, nicht Text
