"""`heimdall install`: Hooks idempotent in .claude/settings*.json eintragen."""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from heimdall.config import HeimdallConfig
from heimdall.db import connect
from heimdall.state import BudgetLedger, StateStore

MARK = "heimdall hook "
FILE_MATCHER = "Bash|Edit|MultiEdit|Write|NotebookEdit|Agent|Task"
Scope = Literal["local", "project"]


class InstallResult(BaseModel):
    settings_path: Path
    settings_changed: bool
    gitignore_changed: bool
    state_path: Path


def _ours(hook: Any) -> bool:
    return isinstance(hook, dict) and MARK in str(hook.get("command", ""))


def heimdall_hooks(command: str) -> dict[str, list[dict[str, Any]]]:
    def entry(sub: str, timeout: int) -> dict[str, Any]:
        return {"type": "command", "command": f"{command} hook {sub}", "timeout": timeout}

    return {
        "PostToolUse": [{"matcher": FILE_MATCHER, "hooks": [entry("post-tool-use", 30)]}],
        "PostToolUseFailure": [{"hooks": [entry("post-tool-use", 30)]}],
        "Stop": [{"hooks": [entry("stop", 600)]}],
        "UserPromptSubmit": [{"hooks": [entry("user-prompt-submit", 15)]}],
    }


def merge_hooks(settings: dict[str, Any], command: str) -> dict[str, Any]:
    """Ersetzt nur Heimdall-Einträge; fremde Hooks und Keys bleiben unverändert."""
    result = dict(settings)
    hooks: dict[str, Any] = dict(result.get("hooks") or {})
    for event, groups in list(hooks.items()):
        kept = []
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict):
                kept.append(group)
                continue
            inner = [h for h in group.get("hooks", []) if not _ours(h)]
            if inner:
                kept.append({**group, "hooks": inner})
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    for event, groups in heimdall_hooks(command).items():
        hooks[event] = [*hooks.get(event, []), *groups]
    result["hooks"] = hooks
    return result


def _ensure_gitignore(root: Path) -> bool:
    path = root / ".gitignore"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if any(line.strip().rstrip("/") == ".heimdall" for line in text.splitlines()):
        return False
    sep = "" if not text or text.endswith("\n") else "\n"
    path.write_text(f"{text}{sep}.heimdall/\n", encoding="utf-8")
    return True


def install(
    cfg: HeimdallConfig, scope: Scope = "local", command: str = "uv run heimdall"
) -> InstallResult:
    name = "settings.local.json" if scope == "local" else "settings.json"
    settings_path = cfg.root / ".claude" / name
    current: dict[str, Any] = {}
    if settings_path.exists():
        raw = settings_path.read_text(encoding="utf-8").strip()
        try:
            current = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise ValueError(f"{settings_path} ist kein gültiges JSON: {exc}") from exc
        if not isinstance(current, dict):
            raise ValueError(f"{settings_path}: JSON-Objekt erwartet")

    merged = merge_hooks(current, command)
    changed = merged != current
    if changed:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")

    con = connect(cfg.db_file)  # legt .heimdall/ samt Schema an
    try:
        state = StateStore(
            con, cfg.state_path, BudgetLedger(con, cfg.budget_limit, settings=cfg.budget)
        )
        state_path = state.render()
    finally:
        con.close()

    return InstallResult(
        settings_path=settings_path,
        settings_changed=changed,
        gitignore_changed=_ensure_gitignore(cfg.root),
        state_path=state_path,
    )
