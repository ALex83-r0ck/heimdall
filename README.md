# heimdall

Heimdall Modkit – lokal-first Build- und Orchestrierungs-Toolkit.

## Quickstart

**1. Plugin installieren** – einmal, gilt danach für alle Projekte:

```bash
claude plugin marketplace add ALex83-r0ck/heimdall
claude plugin install heimdall@heimdall --scope user
```

Ab der nächsten Session bucht Heimdall das Token-Budget aller Projekte gemeinsam, stoppt
Fehler-Loops, kürzt lange Ausgaben und meldet, wenn eine neue Session sinnvoll ist. In den
Projekten selbst entsteht dabei keine Datei; alles liegt unter `~/.heimdall/`
(per `HEIMDALL_HOME` verlegbar).

**2. CLI installieren und Limits setzen** (ohne Limits gibt es keine Ampel):

```bash
uv tool install git+https://github.com/ALex83-r0ck/heimdall
heimdall init-config --global --auto-model   # ~/.heimdall/config.toml, dort budget.* eintragen
heimdall doctor                              # OK/WARN je Prüfung, mit Handlungsempfehlung
```

Es gilt: Defaults < `~/.heimdall/config.toml` < `pyproject.toml` < `.heimdall/config.toml`.

**3. Projekt einrichten (optional)** – für Build-Gate, `STATE.md` und Blocker:

```bash
heimdall install --no-hooks --with-claude-md   # .heimdall/, STATE.md, Regeln in CLAUDE.md
```

| | jedes Projekt | eingerichtet (`.heimdall/` vorhanden) |
|---|---|---|
| Budget, Rollover-Hinweis, LoopGuard, Trimmer | ja | ja |
| Build-Gate beim Stop, `STATE.md`, Blocker, lokales Routing | nein | ja |
| Übergabe (`heimdall rollover`) | `~/.heimdall/handoffs/` | `.heimdall/handoff.md` |

In eingerichteten Projekten führt der Stop-Hook die Gate-Befehle aus der Projekt-Config aus. Ein
fremdes Repo, das schon ein `.heimdall/` mitbringt, vor der ersten Session also prüfen.

Ohne Plugin trägt `heimdall install --command heimdall` die Hooks nur im Projekt ein. Beides
zusammen verarbeitet jedes Ereignis doppelt; `heimdall doctor` warnt davor.

## Stack

- Python 3.13+, Umgebung via `uv`
- Pydantic V2 · DuckDB · Ollama (lokale Inferenz/Embeddings)
- UI optional: PySide6 + Fluent-Widgets (Extra `gui`)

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
uv run heimdall report --days 7    # Auswertung: lohnt sich Kürzen, LoopGuard, Gate, Delegation?
uv run heimdall budget [--json]    # 5h- und Wochenkontingent, Burn-Rate, max_parallel_agents (3/1/0)
uv run heimdall budget set --5h-used 45% --weekly-used 1.2M   # externe Sessions einrechnen
uv run heimdall status             # Phase, Ampeln, Routing, Ollama-Rollen, Blocker
uv run heimdall mode local_only    # hybrid_auto (Default) | cloud_only | local_only
uv run heimdall models [--pull-missing]  # Ollama-Rollen prüfen, fehlende Modelle laden
uv run heimdall delegate --task "…" --files src/a.py   # Teilpaket lokal umsetzen, inkl. Build-Gate
uv run heimdall review --local     # Diff lokal gegen PLAN.md prüfen: PASS (0) | ISSUES (2)
uv run heimdall install --desktop  # MCP-Server in Claude Desktop registrieren
uv run heimdall gui                # Desktop-Kommandozentrale (uv sync --extra gui)
uv run heimdall rollover           # .heimdall/handoff.md (≤2500 Zeichen) für neue Session
uv run heimdall check-handoff out.txt  # Sub-Agent-Vertrag prüfen, auf ≤1200 Zeichen kürzen
```

Konfiguration über `[tool.heimdall]` in `pyproject.toml` (z. B. `budget.limit_5h`,
`loop_threshold`, `[tool.heimdall.gate] min_changed_lines`). Lokale Overrides in
`.heimdall/config.toml`, z. B.:

```toml
[ollama]
fast_model = "qwen2.5:3b"  # Default: qwen2.5-coder:3b (älterer Name: model)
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

## Hybrid-Routing (Cloud/Lokal)

Heimdall misst zwei Fenster: rollierende 5 Stunden und die Woche ab dem konfigurierten Reset.
Die strengere Ampel zählt (`effective_status`: gelb ab 75 %, rot ab 90 %).

| Modus | Verhalten |
|---|---|
| `hybrid_auto` | Grün: Cloud. Gelb/Rot: Claude wird per Hook auf `delegate` und `review --local` gelenkt |
| `cloud_only` | Keine lokale Delegation |
| `local_only` | Immer lokal |

Umgeschaltet wird nur auf Modelle, die schon lokal vorhanden sind. Heruntergeladen wird
ausschließlich mit `heimdall models --pull-missing`.

```toml
[budget]
weekly_token_limit = 20000000
weekly_reset_weekday = 0               # 0 = Montag … 6 = Sonntag, Ortszeit
weekly_reset_hour = 9

[ollama]
fast_model = "qwen2.5:3b"              # Log-Verdichtung
coder_model = "qwen2.5-coder:7b"       # delegate (~4,7 GB)
review_model = "qwen2.5-coder:7b"      # review --local
num_ctx = 8192                         # größer = mehr Dateien je Paket, mehr RAM/VRAM
```

**`delegate`** ändert nur die mit `--files` genannten Dateien. Bleibt das Build-Gate nach allen
Versuchen rot, stellt Heimdall den Ausgangsstand wieder her. Das Gate führt den erzeugten Code
aus (z. B. über Tests), also nur in Projekten verwenden, in denen das in Ordnung ist.

Am besten klappt es mit vorgegebenen Tests: `qwen2.5-coder:7b` implementiert dagegen zuverlässig,
schreibt selbst aber leicht widersprüchliche Tests. Ohne GPU dauert ein Versuch 1–2,5 Minuten; bei
größeren Dateien `ollama.generate_timeout_s` (Default 300) erhöhen.

**`review --local`** ist ein Vorfilter, kein Ersatz für ein Review: Kleine Modelle melden
Fehlalarme und übersehen Fehler. Nicht prüfbare Diff-Teile gelten als Fund, nie als `PASS`.

**`budget set`** setzt den *Gesamt*verbrauch des Fensters auf den angegebenen Wert. Neue
Nutzung zählt danach obendrauf; die Vorbelegung verfällt mit ihrem Fenster.

## Claude Desktop (MCP)

```bash
heimdall install --desktop   # im Projektordner; danach Claude Desktop neu starten
```

Der Eintrag nutzt dieses Projekt als Standard. Die Tools nehmen optional `project` (absoluter
Pfad) entgegen, akzeptieren aber nur Projekte, in denen `heimdall install` gelaufen ist.

Tools: `heimdall_status`, `heimdall_brainstorm_lock`, `heimdall_gate`, `heimdall_delegate`,
`heimdall_review_local`, `heimdall_loop_record`, `heimdall_trim`, `heimdall_budget`,
`heimdall_rollover`, `heimdall_check_handoff`.

## Desktop-GUI

```bash
uv sync --extra gui          # oder: uv tool install "heimdall[gui] @ git+https://github.com/ALex83-r0ck/heimdall"
uv run heimdall gui --shortcut   # Windows: Symbol „Heimdall“ auf Desktop und im Startmenü
uv run heimdall gui              # oder direkt starten
```

Die Verknüpfung startet ohne Konsolenfenster und öffnet das zuletzt genutzte Projekt. Sie zeigt auf
die Umgebung, in der sie angelegt wurde. Ein `uv sync` ohne `--extra gui` entfernt dort Qt; das
Symbol meldet dann, was nachzuinstallieren ist.

**Kommandozentrale:** Fluent-Design wie Windows 11 (Farbschema und Akzentfarbe vom System, umschaltbar),
links eine Navigationsleiste, Ergebnisse als kurze Meldung oben rechts und vollständig auf der Seite
„Aktivität“; alle 2,5 s aktualisiert, Arbeit läuft im Hintergrund, die Oberfläche friert nicht ein. Alles, was Heimdall kann, geht per
Klick – außer den Hooks, dem MCP-Server und Roh-Buchungen (`budget add`, `loop record`):

| Seite | Inhalt |
|---|---|
| Übersicht | Ringe für 5 h, Woche und Kontext („–“ ohne Limit), Routing, Phase/Gate, Übergabe |
| Budget | Verbrauch pro Stunde, Abgleich mit `/usage`, Limits, Reset und Ampel-Schwellen |
| Lokal | Routing-Modus, Ollama-Modelle (laden, neu prüfen), Delegation, lokales Review, Modellwahl |
| Phase | Phase setzen, PLAN.md bestätigen, Gate / nur Build, Blocker, LoopGuard, Schritte |
| Werkzeuge | Übergabe mit Ziel/nächstem Schritt, Log kürzen, Sub-Agent-Rückgabe prüfen, Auswertung, Status, Bilanz |
| Aktivität | Ergebnisse aller Aktionen im Wortlaut, das neueste oben |
| Einstellungen | Projekt wechseln/einrichten, `init-config`, alle Werte global oder je Projekt, Claude Desktop, Verknüpfung, Diagnose |

Jeder vorhandene Ordner lässt sich öffnen. Ohne `.heimdall/` läuft er im **globalen Modus**: Budget,
Kontext und Routing funktionieren, im Ordner wird nichts abgelegt; „Einrichten“ schaltet Gate,
`STATE.md`, Blocker und Delegation frei. Einstellungen schreibt die GUI nur in
`~/.heimdall/config.toml` bzw. `.heimdall/config.toml` – Kommentare bleiben erhalten, die alte Fassung
liegt als `config.toml.bak` daneben, ungültige Kombinationen werden gar nicht erst gespeichert. Die
rechte Spalte zeigt, woher ein Wert stammt; gewinnt eine höhere Ebene (z. B. `pyproject.toml`),
sagt die GUI das beim Speichern.

**Monitor und Infobereich:** „Als Monitor andocken“ macht daraus ein schmales Fenster am rechten
Bildschirmrand, das über anderen Fenstern bleibt. Schließen legt Heimdall in den Infobereich der
Taskleiste (Menü: Öffnen, Monitor, Gate, Übergabe, Beenden); von dort kommen Windows-Benachrichtigungen,
wenn die Ampel schlechter wird, ein Rollover empfohlen ist oder ein neuer Blocker auftaucht. Die zuletzt genutzte Ansicht öffnet
sich beim nächsten Start wieder.

**Updates aus der GUI:** Unter Einstellungen → Updates (und beim Start, abschaltbar) prüft Heimdall
bei GitHub, ob es Neues gibt; im Infobereich kommt dann eine Meldung. „Jetzt aktualisieren“ schließt
die GUI, führt im Hintergrund `git pull --ff-only` + `uv sync --extra gui` (Git-Checkout) bzw.
`uv tool install --force …` (uv-Tool) aus und startet Heimdall neu; das Protokoll steht danach unter
Aktivität. Dafür müssen `uv` (und beim Checkout `git`) im PATH liegen. Außer dieser Prüfung verlässt
nichts die Maschine.

Das Extra zieht PySide6 (Qt, einige hundert MB) und PySide6-Fluent-Widgets (GPLv3) nach. CLI und
MCP-Server kommen ohne Qt aus.

## Qualitäts-Gate

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

`tests/test_gui_app.py` startet die echte Qt-App (ohne Display per `QT_QPA_PLATFORM=offscreen`) und klickt sie
durch: globaler Modus, Limits speichern, Abgleich, Einrichten, Phase, Blocker, Gate, Routing,
Werkzeuge, Projekt-Einstellung, PLAN-Bestätigung, Monitor – jeder Schritt ist ein eigener Test.
Ohne GUI-Extra werden sie übersprungen; abwählen mit `-m "not gui"`. Screenshots aller
Seiten: `HEIMDALL_GUI_SHOTS=<ordner> uv run pytest tests/test_gui_app.py`.

## Arbeitsweise

- Agenten-/Orchestrator-Regeln: [`CLAUDE.md`](CLAUDE.md)
- Gelockter Plan mit Akzeptanzkriterien: [`PLAN.md`](PLAN.md)
- Aktueller Arbeitsstand: [`STATE.md`](STATE.md)
- Commits: Conventional Commits (`feat:`, `fix:`, `refactor:`, `chore:`, `docs:`, `test:`)
