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

## Phase 8 – Globaler Modus: ein Plugin für die ganze Claude-Installation

Nutzerwunsch (2026-12-15): Heimdall wird einmal global installiert (Plugin, Scope `user`) und gehört
zur Claude-Instanz. Kein Einrichten pro Projekt, keine ungefragten Dateien in Projektordnern.

### Arbeitspakete
1. Globales Datenverzeichnis `~/.heimdall/` mit `config.toml` und DuckDB; Rangfolge: Defaults < global < Projekt
2. Budget projektübergreifend in der globalen DB (passt zu `/usage`); LoopGuard/Telemetrie je Projekt getrennt
3. Hooks: ohne Projekt-Einrichtung nur Budget, Rollover-Hinweis, LoopGuard und Trimmer; Build-Gate, STATE.md
   und Blocker-Einträge nur bei vorhandenem `.heimdall/` im Projekt; Nicht-Git-Ordner → Stop-Hook ohne Fehler
4. Rollover-Handoff ohne Projekt-Einrichtung global ablegen (`~/.heimdall/handoffs/<projekt>.md`)
5. `init-config --global`, doctor für globalen Modus, README; Limits 4M/28M (Reset Do 16:00) global übernehmen

### Akzeptanzkriterien
- Hooks in leerem Ordner, Git-Repo und Nicht-Git-Ordner: Exit 0, keine neue Datei im Projekt (Test)
- Verbrauch aus zwei Projekten ergibt eine gemeinsame Ampel ohne Doppelzählung (Test)
- Eingerichtete Projekte verhalten sich wie in v1.1.1; keine doppelten Hooks im Heimdall-Repo
- Parallele Sessions: DuckDB-Lock auf der globalen DB führt nicht zu Fehlern oder spürbarer Wartezeit

### Nicht Teil der Phase
- Linux/macOS-Tests und Lizenz (vom Nutzer zurückgestellt)

## Phase 9 – GUI als vollständige Kommandozentrale (inkl. Rest aus Phase 8)

Nutzerwunsch (2026-12-15): Die GUI soll besser werden und alles steuern können, was Heimdall angeht.
Offen aus Phase 8: GUI und MCP arbeiten nur mit eingerichteten Projekten.

### Arbeitspakete
1. Globaler Modus in GUI und MCP: jeder vorhandene Ordner lässt sich öffnen; Gate, Review, Delegation,
   LoopGuard, Phase/Blocker und PLAN-Lock nur in eingerichteten Projekten (klare Meldung statt Fehler)
2. Einstellungen ohne Texteditor: Limits, Reset, Schwellen, Agenten, Ollama-Modelle, Gate-Schwelle,
   Cache – wahlweise global oder nur für das Projekt; Kommentare der Datei bleiben erhalten, Backup,
   nie ungültig schreiben, Hinweis wenn eine höhere Ebene den Wert überschreibt
3. Alle CLI-Funktionen im Adapter: Phase/Schritt/Blocker, Build-only-Gate, Status, Statistik,
   Übergabe mit Ziel/Nächstem Schritt, LoopGuard zurücksetzen, Kalibrierung entfernen, Projekt
   einrichten (inkl. CLAUDE.md-Regeln), init-config (global/Projekt, Auto-Modell), Claude-Desktop-MCP,
   Desktop-Verknüpfung, Log kürzen, Sub-Agent-Rückgabe prüfen, PLAN.md neu bestätigen
4. Neues Layout: Navigationsleiste (Übersicht, Budget, Lokal, Phase, Werkzeuge, Einstellungen),
   Aktivitätsprotokoll statt einzeiliger Ausgabe, ehrliche Anzeige ohne Limit, Monitor bleibt

### Akzeptanzkriterien
- Adapter und Einstellungs-Schreiber sind headless getestet (globaler Ordner, Rangfolge, Kommentare)
- Nicht eingerichteter Ordner: GUI und MCP liefern Budget/Status, legen dort keine Datei an
- Jede CLI-Funktion außer `hook`, `mcp` und den Roh-Buchungen (`budget add/estimate`, `loop record`)
  ist aus der GUI erreichbar
- GUI startet unter Xvfb ohne Fehler; ruff, ruff format, mypy und pytest grün

## Phase 10 – GUI auf PySide6 + Fluent, Auswertung

Nutzerwunsch (2026-12-16): Die Kivy-Oberfläche wirkt altbacken und startet unter Windows nicht mehr
zuverlässig; Ziel ist eine moderne Windows-Oberfläche. Entscheidung: PySide6 + PySide6-Fluent-Widgets
(Stack-Regel in CLAUDE.md angepasst). Zusätzlich: Auswertung, ob sich die Heimdall-Mechanismen lohnen.

### Arbeitspakete
1. `heimdall report`: Nutzung und Wirkung (Kürzung, LoopGuard, Gate, Delegation, Rollover) mit festen
   Schwellen, nur lesend
2. Qt-App mit allen Funktionen aus Phase 9, Hintergrund-Threads, Fluent-Dialoge, Monitor
3. Infobereich mit Menü und Windows-Benachrichtigungen (Ampel schlechter, Rollover, neuer Blocker)
4. GUI-Klicktests offscreen im selben Prozess, CI ohne Kivy-Umgebungsvariablen
5. Updates aus der GUI (Nachtrag 2026-12-16): prüfen gegen `main`, auf Klick aktualisieren und neu
   starten, ohne Terminal

### Akzeptanzkriterien
- Der Kern (CLI, MCP, Adapter) importiert nie Qt
- Alle 18 Klickschritte grün unter `QT_QPA_PLATFORM=offscreen`; ruff, ruff format, mypy, pytest grün
- Windows-CI grün
