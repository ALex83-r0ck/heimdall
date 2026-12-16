"""Updates aus der GUI: Installationsart, Prüfung und der losgelöste Helfer."""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from heimdall import updater
from heimdall.updater import Install

PYPROJECT = '[project]\nname = "heimdall"\nversion = "{}"\n'


def test_detect(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src" / "heimdall").mkdir(parents=True)
    (repo / ".git").mkdir()
    assert updater.detect(repo / "src" / "heimdall", tmp_path) == Install("checkout", repo)
    env = tmp_path / "tools" / "heimdall"
    (env / "lib" / "heimdall").mkdir(parents=True)
    (env / "uv-receipt.toml").write_text("", encoding="utf-8")
    assert updater.detect(env / "lib" / "heimdall", env).kind == "tool"
    assert updater.detect(tmp_path / "x" / "heimdall", tmp_path).kind == "unknown"


def test_check_tool_compares_versions(tmp_path: Path) -> None:
    tool = Install("tool", tmp_path)
    newer = updater.check(tool, fetch=lambda _: PYPROJECT.format("1.10.0"), current="1.9.0")
    assert newer.available and newer.latest == "1.10.0" and "1.10.0 verfügbar" in newer.text
    same = updater.check(tool, fetch=lambda _: PYPROJECT.format("1.4.0"), current="1.4.0")
    assert not same.available and "aktuell" in same.text

    def offline(_: str) -> str:
        raise OSError("kein Netz")

    failed = updater.check(tool, fetch=offline)
    assert not failed.available and "nicht möglich" in failed.text
    unknown = updater.check(
        Install("unknown", tmp_path), fetch=lambda _: PYPROJECT.format("99.0.0"), current="1.0.0"
    )
    assert not unknown.available and "von Hand" in unknown.text


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True,
    )  # fmt: skip


def test_check_checkout_counts_new_commits(tmp_path: Path) -> None:
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "pyproject.toml").write_text(PYPROJECT.format("1.4.0"), encoding="utf-8")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "a")
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    install = Install("checkout", clone)
    assert not updater.check(install, current="1.4.0").available
    (origin / "pyproject.toml").write_text(PYPROJECT.format("1.5.0"), encoding="utf-8")
    _git(origin, "commit", "-qam", "b")
    info = updater.check(install, current="1.4.0")
    assert info.available and info.behind == 1 and info.latest == "1.5.0"
    assert "1 neue Commits (Version 1.5.0)" in info.text


def test_commands_need_uv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("heimdall.updater.shutil.which", lambda name: f"/bin/{name}")
    checkout = updater.commands(Install("checkout", tmp_path))
    assert checkout == [["/bin/git", "pull", "--ff-only"], ["/bin/uv", "sync", "--extra", "gui"]]
    assert updater.commands(Install("tool", tmp_path))[0][:3] == ["/bin/uv", "tool", "install"]
    with pytest.raises(ValueError, match="von Hand"):
        updater.commands(Install("unknown", tmp_path))
    monkeypatch.setattr("heimdall.updater.shutil.which", lambda name: None)
    with pytest.raises(ValueError, match="uv nicht gefunden"):
        updater.commands(Install("tool", tmp_path))


def test_helper_runs_commands_and_relaunches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEIMDALL_HOME", str(tmp_path / "home"))
    marker = tmp_path / "relaunched"
    script = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('ja')"
    monkeypatch.setattr(
        updater, "commands", lambda _: [[sys.executable, "-c", "print('update ok')"]]
    )
    folder = updater.start(
        Install("tool", tmp_path), [sys.executable, "-c", script, str(marker)], pid=999_999
    )
    assert (folder / "job.json").is_file()
    for _ in range(100):
        if marker.is_file():
            break
        time.sleep(0.1)
    assert marker.is_file(), "GUI wurde nicht neu gestartet"
    result = updater.take_result()
    assert result is not None and result["ok"] is True and "update ok" in str(result["log"])
    assert updater.take_result() is None  # nur einmal gemeldet


def test_helper_reports_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEIMDALL_HOME", str(tmp_path / "home"))
    failing = [sys.executable, "-c", "import sys; sys.exit('pull geht nicht')"]
    monkeypatch.setattr(updater, "commands", lambda _: [failing, [sys.executable, "-c", "1"]])
    updater.start(Install("tool", tmp_path), [], pid=999_999)
    path = updater.result_file()
    for _ in range(100):
        if path.is_file():
            break
        time.sleep(0.1)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["ok"] is False and "pull geht nicht" in data["log"]
    assert data["log"].count("$ ") == 1  # nach dem Fehler abgebrochen
