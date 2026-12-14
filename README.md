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
