import json
from pathlib import Path

import pytest

from heimdall.config import HeimdallConfig
from heimdall.installer import (
    RULES_BEGIN,
    RULES_END,
    heimdall_hooks,
    install,
    merge_rules,
    rules_template,
)

REPO = Path(__file__).resolve().parents[1]


def test_plugin_manifest_is_valid() -> None:
    manifest = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "heimdall"
    assert all(c.islower() or c == "-" for c in manifest["name"])
    assert manifest["version"].count(".") == 2 and manifest["description"]
    market = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert [p["name"] for p in market["plugins"]] == ["heimdall"]
    assert market["plugins"][0]["source"] == "./"


def test_plugin_hooks_match_installer() -> None:
    data = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    assert data == {"hooks": heimdall_hooks('uv run --project "${CLAUDE_PLUGIN_ROOT}" heimdall')}


def test_template_is_compact_and_packaged() -> None:
    rules = rules_template()
    assert rules.startswith("## Heimdall") and len(rules) < 2000
    assert RULES_BEGIN not in rules


def _install(root: Path) -> bool:
    return install(HeimdallConfig(root=root), with_claude_md=True).claude_md_changed


def test_with_claude_md_is_idempotent_and_keeps_project_text(tmp_path: Path) -> None:
    own = "# Projekt\r\n\r\nEigene Regel ä\n  mit gemischten Zeilenenden\r\n"
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_bytes(own.encode("utf-8"))

    assert _install(tmp_path) is True
    first = claude_md.read_bytes()
    assert first.startswith(own.encode("utf-8"))
    assert first.count(RULES_BEGIN.encode()) == 1 and first.count(RULES_END.encode()) == 1

    assert _install(tmp_path) is False
    assert claude_md.read_bytes() == first

    # Nutzer ergänzt Text nach dem Block → bleibt bei erneutem Install unverändert
    claude_md.write_bytes(first + b"\r\nNachtrag\r\n")
    assert _install(tmp_path) is False
    assert claude_md.read_bytes().endswith(b"\r\nNachtrag\r\n")


def test_outdated_rules_block_is_replaced_in_place() -> None:
    text = f"Vorher\n{RULES_BEGIN}\nalt\n{RULES_END}\nNachher\n"
    merged = merge_rules(text, "neu")
    assert merged == f"Vorher\n{RULES_BEGIN}\nneu\n{RULES_END}\nNachher\n"


def test_incomplete_markers_are_refused() -> None:
    with pytest.raises(ValueError, match="unvollständig"):
        merge_rules(f"x\n{RULES_BEGIN}\n", "neu")


def test_claude_md_untouched_without_flag(tmp_path: Path) -> None:
    install(HeimdallConfig(root=tmp_path))
    assert not (tmp_path / "CLAUDE.md").exists()


def test_local_scope_gitignores_local_settings(tmp_path: Path) -> None:
    install(HeimdallConfig(root=tmp_path))
    lines = (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".heimdall/" in lines and ".claude/settings.local.json" in lines
    install(HeimdallConfig(root=tmp_path), scope="project")
    assert (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines() == lines


def test_no_hooks_leaves_settings_alone(tmp_path: Path) -> None:
    res = install(HeimdallConfig(root=tmp_path), hooks=False, with_claude_md=True)
    assert not res.settings_changed and not res.settings_path.exists()
    assert res.claude_md_changed and (tmp_path / "STATE.md").is_file()


def test_broken_claude_md_aborts_before_any_write(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text(f"x\n{RULES_BEGIN}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unvollständig"):
        install(HeimdallConfig(root=tmp_path), with_claude_md=True)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["CLAUDE.md"]
