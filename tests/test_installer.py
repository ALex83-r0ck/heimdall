import json
from pathlib import Path

import pytest

from heimdall.config import load_config
from heimdall.installer import MARK, install

USER_HOOKS = {
    "permissions": {"allow": ["Bash(ls)"]},
    "hooks": {
        "PostToolUse": [
            {"matcher": "Write", "hooks": [{"type": "command", "command": "prettier --write"}]}
        ],
        "Notification": [{"hooks": [{"type": "command", "command": "notify-send hi"}]}],
    },
}


def _settings(root: Path) -> dict[str, object]:
    data: dict[str, object] = json.loads(
        (root / ".claude" / "settings.local.json").read_text(encoding="utf-8")
    )
    return data


def test_install_is_idempotent_and_keeps_user_hooks(tmp_path: Path) -> None:
    path = tmp_path / ".claude" / "settings.local.json"
    path.parent.mkdir()
    path.write_text(json.dumps(USER_HOOKS), encoding="utf-8")
    cfg = load_config(tmp_path)

    first = install(cfg)
    after_first = path.read_text(encoding="utf-8")
    second = install(cfg)

    assert first.settings_changed and not second.settings_changed
    assert path.read_text(encoding="utf-8") == after_first
    data = _settings(tmp_path)
    hooks = data["hooks"]
    assert isinstance(hooks, dict)
    assert data["permissions"] == USER_HOOKS["permissions"]
    assert hooks["Notification"] == USER_HOOKS["hooks"]["Notification"]  # type: ignore[index]
    commands = [h["command"] for g in hooks["PostToolUse"] for h in g["hooks"]]
    assert commands.count("prettier --write") == 1
    assert sum(MARK in c for c in commands) == 1
    assert MARK + "stop" in hooks["Stop"][0]["hooks"][0]["command"]
    assert "PostToolUseFailure" in hooks


def test_install_creates_state_db_and_gitignore(tmp_path: Path) -> None:
    res = install(load_config(tmp_path), scope="project", command="heimdall")
    assert res.settings_path == tmp_path / ".claude" / "settings.json"
    assert (tmp_path / ".heimdall").is_dir()
    assert "<!-- heimdall:begin -->" in (tmp_path / "STATE.md").read_text(encoding="utf-8")
    assert ".heimdall/" in (tmp_path / ".gitignore").read_text(encoding="utf-8")
    assert not install(load_config(tmp_path), scope="project", command="heimdall").gitignore_changed


def test_install_command_change_replaces_old_entries(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    install(cfg, command="uv run heimdall")
    install(cfg, command="heimdall")
    stop_cmds = [h["command"] for g in _settings(tmp_path)["hooks"]["Stop"] for h in g["hooks"]]  # type: ignore[index]
    assert stop_cmds == ["heimdall hook stop"]


def test_invalid_settings_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / ".claude" / "settings.local.json"
    path.parent.mkdir()
    path.write_text("{kaputt", encoding="utf-8")
    with pytest.raises(ValueError):
        install(load_config(tmp_path))
    assert path.read_text(encoding="utf-8") == "{kaputt"
