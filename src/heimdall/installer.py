"""`heimdall install`: Hooks idempotent in .claude/settings*.json eintragen."""

import json
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from heimdall.config import HeimdallConfig
from heimdall.db import connect
from heimdall.state import BudgetLedger, StateStore

MARK = "heimdall hook "
FILE_MATCHER = "Bash|Edit|MultiEdit|Write|NotebookEdit|Agent|Task"
Scope = Literal["local", "project"]
RULES_BEGIN = "<!-- heimdall:rules:begin -->"
RULES_END = "<!-- heimdall:rules:end -->"
LOCAL_SETTINGS = ".claude/settings.local.json"


class InstallResult(BaseModel):
    settings_path: Path
    settings_changed: bool
    gitignore_changed: bool
    state_path: Path
    claude_md_changed: bool = False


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


def _ensure_gitignore(root: Path, scope: Scope) -> bool:
    path = root / ".gitignore"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    present = {line.strip().lstrip("/").rstrip("/") for line in text.splitlines()}
    wanted = [".heimdall/"] + ([LOCAL_SETTINGS] if scope == "local" else [])
    missing = [w for w in wanted if w.rstrip("/") not in present]
    if not missing:
        return False
    sep = "" if not text or text.endswith("\n") else "\n"
    path.write_text(text + sep + "".join(f"{m}\n" for m in missing), encoding="utf-8")
    return True


def rules_template() -> str:
    return files("heimdall").joinpath("templates/CLAUDE.heimdall.md").read_text(encoding="utf-8")


def merge_rules(text: str, rules: str, nl: str = "\n") -> str:
    """Setzt den Regelblock zwischen die Marker; Text außerhalb bleibt byte-gleich."""
    block = nl.join([RULES_BEGIN, *rules.strip().splitlines(), RULES_END])
    start, end = text.find(RULES_BEGIN), text.find(RULES_END)
    if start != -1 and end > start:
        return text[:start] + block + text[end + len(RULES_END) :]
    if start != -1 or end != -1:
        raise ValueError("CLAUDE.md: Heimdall-Regelmarker unvollständig, bitte manuell bereinigen")
    if not text:
        return block + nl
    sep = nl if text.endswith(("\n", "\r")) else nl + nl
    return text + sep + block + nl


def prepare_claude_md(root: Path) -> bytes | None:
    """Neuer CLAUDE.md-Inhalt oder None (unverändert); wirft vor jedem Schreibzugriff."""
    path = root / "CLAUDE.md"
    try:
        text = path.read_bytes().decode("utf-8") if path.exists() else ""
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} ist kein UTF-8: {exc}") from exc
    merged = merge_rules(text, rules_template(), "\r\n" if "\r\n" in text else "\n")
    return None if merged == text else merged.encode("utf-8")


def install_claude_md(root: Path) -> bool:
    content = prepare_claude_md(root)
    if content is not None:
        (root / "CLAUDE.md").write_bytes(content)  # ohne Newline-Übersetzung
    return content is not None


def install(
    cfg: HeimdallConfig,
    scope: Scope = "local",
    command: str = "uv run heimdall",
    with_claude_md: bool = False,
    hooks: bool = True,
) -> InstallResult:
    claude_md = (
        prepare_claude_md(cfg.root) if with_claude_md else None
    )  # erst prüfen, dann schreiben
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

    merged = merge_hooks(current, command) if hooks else current  # Plugin bringt eigene Hooks
    changed = merged != current
    if changed:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")

    if claude_md is not None:
        (cfg.root / "CLAUDE.md").write_bytes(claude_md)  # ohne Newline-Übersetzung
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
        gitignore_changed=_ensure_gitignore(cfg.root, scope),
        state_path=state_path,
        claude_md_changed=claude_md is not None,
    )
