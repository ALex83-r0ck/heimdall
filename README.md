# heimdall

Heimdall Modkit – lokal-first Build- und Orchestrierungs-Toolkit.

## Stack

- Python 3.13+, Umgebung via `uv`
- Pydantic V2 · DuckDB · Ollama (lokale Inferenz/Embeddings)
- UI optional: Kivy/KivyMD oder CLI/TUI

## Setup

```bash
uv sync
```

## Nutzung

```bash
uv run heimdall install            # Hooks in .claude/settings.local.json, .heimdall/ + STATE.md
uv run heimdall gate               # REVIEW_READY (0) | BUILD_FAILED (1) | SKIP_REVIEW (2)
uv run heimdall trim log.txt       # Kopf + Fehlerkern + Ende
uv run heimdall loop record --tool Bash --error "KeyError: x"   # OK | BLOCKED (2)
uv run heimdall state show         # Phase, Blocker, Schritte, Token-Budget
uv run heimdall trim --smart log.txt  # lange Fehler-Logs lokal per Ollama verdichten (Fallback: trim)
uv run heimdall stats              # eingesparte Tokens, Loops, Fallback-Quote, Gates
```

Konfiguration über `[tool.heimdall]` in `pyproject.toml` (z. B. `token_budget_5h`,
`loop_threshold`, `[tool.heimdall.gate] min_changed_lines`). Lokale Overrides in
`.heimdall/config.toml`, z. B.:

```toml
[ollama]
model = "qwen2.5:3b"     # Default: qwen2.5-coder:3b
timeout_s = 4.0          # nur localhost-Endpoints erlaubt
```

## Qualitäts-Gate

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

## Arbeitsweise

- Agenten-/Orchestrator-Regeln: [`CLAUDE.md`](CLAUDE.md)
- Aktueller Arbeitsstand & Phasenplan: [`STATE.md`](STATE.md)
- Commits: Conventional Commits (`feat:`, `fix:`, `refactor:`, `chore:`, `docs:`, `test:`)
