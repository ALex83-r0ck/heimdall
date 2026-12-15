# heimdall

Heimdall Modkit – lokal-first Build- und Orchestrierungs-Toolkit.

## Quickstart

**1. Installieren** – eine der beiden Varianten:

```bash
# a) CLI global per uv (direkt von GitHub; alternativ: gh repo clone ALex83-r0ck/heimdall && uv tool install ./heimdall)
uv tool install git+https://github.com/ALex83-r0ck/heimdall

# b) als Claude-Code-Plugin (bringt die Hooks mit; in Claude Code eingeben)
/plugin marketplace add ALex83-r0ck/heimdall
/plugin install heimdall@heimdall
```

**2. Im eigenen Projekt einrichten:**

```bash
heimdall install --command heimdall --with-claude-md  # Hooks, .heimdall/, STATE.md, Regeln in CLAUDE.md
heimdall init-config --auto-model                      # kommentierte .heimdall/config.toml, lokales Modell erkennen
heimdall doctor                                        # OK/WARN je Prüfung, mit Handlungsempfehlung
```

Mit dem Plugin (b) bringt das Plugin die Hooks mit: dann `heimdall install --no-hooks
--with-claude-md` verwenden (doctor warnt, falls Hooks doppelt registriert sind).
`--command heimdall` ist nötig, wenn Heimdall per `uv tool` installiert ist; der Default
`uv run heimdall` setzt Heimdall als Projekt-Dependency voraus.

**3. Arbeiten:** Die Hooks buchen Token-Budget, stoppen Fehler-Loops und melden, wenn ein
Rollover sinnvoll ist. Dann:

```bash
heimdall rollover      # schreibt .heimdall/handoff.md
```

…und eine neue Claude-Code-Session mit „Lies .heimdall/handoff.md" starten.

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
uv run heimdall install --with-claude-md  # zusätzlich Regelblock in CLAUDE.md (idempotent)
uv run heimdall doctor [--json]    # Config, Ollama-Modell, Hooks, DuckDB, STATE-Marker prüfen
uv run heimdall init-config [--auto-model] [--force]  # kommentierte .heimdall/config.toml
uv run heimdall gate               # REVIEW_READY (0) | BUILD_FAILED (1) | SKIP_REVIEW (2)
uv run heimdall trim log.txt       # Kopf + Fehlerkern + Ende
uv run heimdall loop record --tool Bash --error "KeyError: x"   # OK | BLOCKED (2)
uv run heimdall state show         # Phase, Blocker, Schritte, Token-Budget
uv run heimdall trim --smart log.txt  # lange Fehler-Logs lokal per Ollama verdichten (Fallback: trim)
uv run heimdall stats              # eingesparte Tokens, Loops, Fallback-Quote, Gates
uv run heimdall budget [--json]    # 5h-Restkontingent, Burn-Rate, max_parallel_agents (3/1/0)
uv run heimdall rollover           # .heimdall/handoff.md (≤2500 Zeichen) für neue Session
uv run heimdall check-handoff out.txt  # Sub-Agent-Vertrag prüfen, auf ≤1200 Zeichen kürzen
```

Konfiguration über `[tool.heimdall]` in `pyproject.toml` (z. B. `budget.limit_5h`,
`loop_threshold`, `[tool.heimdall.gate] min_changed_lines`). Lokale Overrides in
`.heimdall/config.toml`, z. B.:

```toml
[ollama]
model = "qwen2.5:3b"     # Default: qwen2.5-coder:3b
timeout_s = 4.0          # nur localhost-Endpoints erlaubt

[budget]
limit_5h = 2000000       # gewichtete Tokens pro 5h-Fenster
warn_pct = 0.75          # gelb
critical_pct = 0.90      # rot

[cache]
ttl_s = 300
context_soft_tokens = 60000
context_hard_tokens = 120000
```

In `pyproject.toml` entsprechend unter `[tool.heimdall.budget]` / `[tool.heimdall.cache]`.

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
