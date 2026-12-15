# PLAN
<!-- heimdall:plan:locked sha256=5ac0093623a7656e -->

## Ziel
Heimdall als hybrider Cloud/Lokal-Orchestrator mit 5h- und Wochenbudget, lokaler Ollama-Delegation, Claude-Desktop-MCP und KivyMD-Steuerzentrale; Release v1.1.0.

## Tech-Stack (verbindlich)
- Python 3.13+, Umgebung ausschließlich über uv
- Pydantic V2 für Schemata
- DuckDB als lokale Embedded-DB
- Ollama über die lokale HTTP-API, ohne Proxy und Redirects
- Kivy/KivyMD nur als optionales Extra `gui`
- Conventional Commits

## Gate-Befehle
- `uv run ruff check .`
- `uv run ruff format --check .`
- `uv run mypy .`
- `uv run pytest`

## Phase 6 – 5h+Wochen-Budget, Hybrid-Ollama-Delegation & Claude-Desktop-MCP

### Arbeitspakete
- 6.1 Dual-Window-Budget, Routing-Modus, Modellrollen
- 6.2 heimdall delegate und heimdall review --local
- 6.3 heimdall mcp und heimdall install --desktop

### Akzeptanzkriterien
- budget und budget set berechnen 5h- und 7-Tage-Kontingent getrennt aus DuckDB; die strengere Ampel bestimmt effective_status und max_parallel_agents
- delegate schreibt Dateiänderungen, läuft gegen das Build-Gate, respektiert max_retries und LoopGuard und liefert das 4-Felder-Format mit <= 1200 Zeichen
- mcp beantwortet initialize, tools/list und tools/call nach MCP-Spezifikation; install --desktop registriert den Eintrag idempotent
- ruff check, ruff format --check, mypy und pytest sind grün; Review durchgeführt und auf main gepusht

## Phase 7 – KivyMD Desktop-GUI, End-to-End-Harness-Test & Release v1.1.0

### Arbeitspakete
- 7.1 Optionales GUI-Extra und DashboardSnapshot-Adapter
- 7.2 KivyMD-Kommandozentrale mit 4 Panels
- 7.3 E2E-Harness-Test und Release v1.1.0

### Akzeptanzkriterien
- heimdall gui startet die KivyMD-App bzw. gibt ohne Extra gui eine saubere Meldung aus; der DashboardSnapshot-Adapter ist über pytest abgedeckt
- Alle 4 Panels zeigen Live-Daten aus DuckDB/Config und führen budget set, mode, gate, review --local, rollover mit Clipboard und models pull fehlerfrei aus
- tests/test_e2e_harness.py läuft komplett grün
- ruff check, ruff format --check, mypy und pytest sind grün; Release v1.1.0 ist auf GitHub veröffentlicht
