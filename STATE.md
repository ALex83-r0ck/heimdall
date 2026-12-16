# STATE

## Aktuelle Phase
Phase 10 – GUI auf PySide6 + Fluent, `heimdall report`, Updates aus der GUI (v1.5.1, Review durch; Live-Test unter Windows offen)

## Abgeschlossen
- Phase 0 – Bootstrap: uv-Projekt (`src/heimdall`), ruff/pytest/mypy, CLAUDE.md, README
- Phase 1 – Kern-Toolkit: State & Budget Tracker, LoopGuard, Phase-Gate CLI, Ingress-Trimmer (Review bestanden)
- Phase 2 – Claude-Code-Hooks (PostToolUse/PostToolUseFailure/Stop), `heimdall install`, Fix für Repos ohne Commit (Review bestanden)
- Phase 3 – Lokale Ollama-Vorauswertung, semantische Signaturen, Telemetrie + `heimdall stats` (Review bestanden)
- Phase 4 – Dual-Signatur-LoopGuard, BudgetGovernor (5h-Pacing), Context-/Cache-Watcher + `heimdall rollover`, `heimdall check-handoff` (Review bestanden)
- Phase 5 – Exakte Transcript-Dedup, `heimdall doctor`, Claude-Code-Plugin + CLAUDE.md-Template, `init-config`, README-Quickstart (Review bestanden, 3 Befunde behoben)
- Phase 6 – Wochenbudget + Kalibrierung, Routing-Modi, Modellrollen, `delegate`, `review --local`, MCP-Server, `install --desktop` (Review bestanden, 2 Befunde behoben)
- Phase 7 – GUI (State-Adapter + KivyMD-Dashboard), E2E-Harness, Release v1.1.0 (Review bestanden)
- Phase 8 – Globaler Modus, gemeinsames Budget, v1.2.0 (gemergt, PR #2)
- Phase 9 – GUI-Kommandozentrale: Navigationsleiste + 6 Seiten, Aktivitätsprotokoll, Einstellungs-Schreiber, globaler Modus in GUI und MCP, v1.3.0 (Selbst-Review: 1 Befund behoben)
- Phase 10 – Qt/Fluent-GUI mit Infobereich und Benachrichtigungen, `heimdall report`, v1.4.0; Updates aus der GUI, v1.5.0

## Phasenplan
| Phase | Inhalt | Status |
|---|---|---|
| 0 | Bootstrap & Gate-Tooling | ✅ |
| 1 | State/Budget, LoopGuard, Gate-CLI, Trimmer | ✅ |
| 2 | Claude-Code-Hooks, Installer, Fix Repos ohne Commit | ✅ |
| 3 | Ollama-Vorauswertung, semantische Signatur, Telemetrie/stats | ✅ |
| 4 | Dual-LoopGuard, Budget-Pacing, Rollover, Sub-Agent-Vertrag | ✅ |
| 5 | Exakte Dedup, doctor, Plugin/CLAUDE.md-Template, init-config | ✅ |
| 6 | Wochenbudget, Routing, delegate/review --local, Desktop-MCP (Details: PLAN.md) | ✅ |
| 7 | KivyMD-GUI, E2E-Harness, Release v1.1.0 (Details: PLAN.md) | ✅ |
| 8 | Globaler Modus: ein Plugin für alle Projekte (Details: PLAN.md) | ✅ |
| 9 | GUI als vollständige Kommandozentrale, globaler Modus in GUI/MCP (Details: PLAN.md) | ✅ |
| 10 | GUI auf PySide6 + Fluent, Auswertung `report` (Details: PLAN.md) | ✅ |

## Entscheidungen
- CLI via argparse (keine neue Dependency); Exit-Codes: 0 ok, 1 Fehler/Build rot, 2 SKIP_REVIEW bzw. BLOCKED (passt zu Claude-Code-Hook-Semantik „exit 2 = blockieren“)
- Build-Gate fail-fast (ruff → pytest), Fehlerausgabe läuft durch den Trimmer
- Event-Gate zählt `git diff --numstat <base>` + ungetrackte Textdateien; Default-Schwelle 15 Zeilen
- LoopGuard: Hash aus (tool, target, error) mit normalisierten Hex-Adressen/Whitespace; Serie nur bei direkt aufeinanderfolgenden Events; `loop progress` setzt zurück; Blocker wird einmal pro Serie geschrieben
- STATE.md: Heimdall pflegt nur den Block zwischen `<!-- heimdall:begin/end -->`, Rest bleibt manuell
- DuckDB-Ledger unter `.heimdall/` (gitignored); Token-Pace = Budget/5 pro Stunde
- Konfiguration über `[tool.heimdall]` in pyproject.toml
- Hooks entscheiden per JSON auf Exit 0: BLOCKED → `continue:false` + `stopReason`; Stop bei rotem Build → `decision:block`; Status → `systemMessage`; Hook-Absturz → Exit 1 (nicht blockierend)
- LoopGuard zählt nur PostToolUseFailure-Fehler und Dateiänderungen (Hash des tool_input); Serien pro `session_id`
- Bash-Ausgabe > Trim-Limit wird per `updatedToolOutput` gekürzt; Tool-Ausgaben werden als geschätzte Tokens gebucht
- Stop-Hook: ohne Änderungen kein Gate; gleicher roter Stand 2× → Eskalation an Nutzer; grünes Gate setzt Serie zurück
- Repo ohne Commit: `git diff --cached` + ungetrackte Dateien
- Installer: Default `.claude/settings.local.json`, ersetzt nur Einträge mit `heimdall hook `, ungültiges JSON wird nie überschrieben
- DuckDB-Lock: `connect` wiederholt bis 2 s; Stop-Gate läuft ohne offene DB

- Ollama: nur `urllib` (keine neue Dependency), ohne Proxy/Redirects, Endpoint nur localhost; `format` = LogDigest-JSON-Schema, `num_predict` 150, temperature 0, keep_alive 10m
- Modell sieht vorgekürzte Fassung (≤120 Zeilen); Ausgabe = Digest + max. 5 Original-Fehlerzeilen als Halluzinations-Anker; ist Digest nicht kürzer → deterministisch
- Fallback bei Transportfehler, Timeout, ungültigem JSON/Schema; Transportfehler öffnen Schutzschalter `.heimdall/ollama.offline` (60 s), da Windows ~2 s pro Connection-Refused braucht
- Signatur zusätzlich lokal normalisiert (Hex, Zahlen, Temp-Pfade); Gate-Checks tragen `signature` für den Stop-LoopGuard
- Config: `[tool.heimdall.ollama]` in pyproject, überschreibbar durch `.heimdall/config.toml`
- Gemessen (qwen2.5:3b, lokal): 200-Zeilen-Traceback 10 664 → 290 Zeichen; kalt ~15 s, warm ~3,2 s (Default-Timeout 4 s → Kaltstart fällt zurück)
- ~~Bekannt: Signaturquellen-Wechsel~~ → behoben in Phase 4

- LoopGuard: zwei Hash-Ketten (deterministisch aus Rohtext + semantisch aus Ollama); BLOCKED, sobald eine davon 2× hintereinander trifft (`matched_by`)
- Budget aus echtem Transcript-Usage (Byte-Cursor, Dedup pro message.id); geschätzte PostToolUse-Buchung entfernt; Sidechain zählt zum Budget, nicht zum Kontext
- Gewichte: input 1, output 1, cache_read 0.1, cache_write 1.25; Fenster = 5 Stundenscheiben; Pace = Limit/5
- Ampel: rot ≥90 %, gelb ≥75 % oder Burn-Rate über Pace; Agents 3/1/0
- UserPromptSubmit-Hook meldet Rollover (Kontext >60k + Cache kalt >300 s, oder >120k) und Budget ≠ grün
- Agent/Task-Ausgaben > 1200 Zeichen werden per `updatedToolOutput` auf STATUS/FILES/DELTA/BLOCKER verdichtet (nur bei Text-Content-Blöcken)
- `heimdall rollover` schreibt `.heimdall/handoff.md` (≤2500 Zeichen); Config unter `[tool.heimdall.budget]` / `[tool.heimdall.cache]`
- ~~Bekannt: Transcript-Dedup nur letzte message.id~~ → behoben in Phase 5

- Dedup-Tabelle `booked_messages` (Key message.id → requestId → uuid), global über Sessions; Delta-Buchung bei nachträglich wachsender Usage; Cleanup >24 h (nach Buchungszeit)
- `heimdall doctor` [--json]: Befunde nur OK/WARN, Exit 0 = alles OK, 1 = mind. ein WARN; läuft vor `load_config` (ungültige Config = Befund, dann Defaults); prüft Ollama per GET `/api/tags` (gleicher Proxy-/Redirect-freier Opener, Timeout ≤3 s, Modell ohne Tag = `:latest`), Hooks nur in Projekt-`.claude/settings(.local).json`, DB nur wenn Datei existiert (legt keine an), STATE-Marker genau 1× in richtiger Reihenfolge
- Plugin: `.claude-plugin/plugin.json` + `marketplace.json` (source `./`, installierbar per `/plugin marketplace add ALex83-r0ck/heimdall`); Hooks in `hooks/hooks.json` (Konventionspfad, nicht in plugin.json referenziert) mit `uv run --project "${CLAUDE_PLUGIN_ROOT}" heimdall`, per Test synchron zu `heimdall_hooks()`; kein `license`-Feld (kein LICENSE im Repo)
- doctor erkennt Plugin über `enabledPlugins` (Projekt- und User-settings) und warnt bei Doppelregistrierung Plugin + settings
- Regel-Template liegt als Paketdaten unter `src/heimdall/templates/CLAUDE.heimdall.md` (statt Repo-`templates/`, damit es im Wheel landet); `install --with-claude-md` schreibt byte-genau (keine Newline-Übersetzung, CRLF wird übernommen), unvollständige Marker → Fehler statt Überschreiben
- `install --scope local` trägt zusätzlich `.claude/settings.local.json` in .gitignore ein
- `heimdall init-config`: alle Werte auskommentiert (lokale Datei überschreibt pyproject, aktive Defaults würden Projektwerte ersetzen); Inhalt aus `HeimdallConfig()`-Defaults generiert (Roundtrip-Test); aktiver Header nur bei aktivem Wert; vorhandene Datei nur mit `--force`; geschrieben wird nur, was validiert
- Modellerkennung (`initconfig.check_model`, auch von doctor genutzt): „passend“ = kein Embedding-Modell (Name `embed`, Familie bert/nomic-bert) und ≤8B Parameter; `--auto-model` setzt nur bei genau einem Kandidaten; doctor verweist dann auf `init-config --force --auto-model`
- Lokal: `.heimdall/config.toml` mit `ollama.model = "qwen2.5:3b"` erzeugt; doctor komplett OK
- Review-Fixes Phase 5: doctor öffnet DuckDB read-only (keine Migration, fehlende Tabellen = WARN); `init-config --auto-model` auf vorhandener Datei patcht nur `[ollama] model` (+ `.bak`), `--force` schreibt immer `.bak`; `install` bereitet CLAUDE.md vor jedem Schreibzugriff vor (kein halbes Install); `install --no-hooks` für Plugin-Nutzer
- Bekannt/akzeptiert: Dedup-Einträge >24 h gelöscht → bei neu geschriebenem Transkript könnten alte Nachrichten erneut gebucht werden (außerhalb des 5h-Fensters irrelevant)
- Sub-Agent-Dateien `<session>/subagents/*.jsonl` werden mit eingelesen (eigener Cursor `<session>#<stem>`, immer Sidechain → nur Budget)

- Phase 6 – Kalibrierung (`budget set`) setzt den Gesamtverbrauch, nicht einen Aufschlag; `last_id` verhindert Doppelzählung nachgebuchter Nachrichten; verfällt mit ihrem Fenster
- Wochenfenster ist fix ab Reset (Ortszeit, DST-fest), 5h-Fenster bleibt rollierend; Dedup-Aufbewahrung daher 24 h → 8 Tage
- `effective_status` ist ein berechnetes Feld (strengere Ampel); Routing: hybrid_auto lenkt bei gelb/rot per UserPromptSubmit-Hook auf lokal, sofern `coder_model` vorhanden ist
- `cloud_only` sperrt delegate/review --local; Ollama-Cloud-Modelle (`…-cloud`) werden in der Config abgelehnt (Tier-0)
- delegate: Suchen/Ersetzen-Edits, nur Dateien aus `--files`, `.git/.heimdall/.claude/PLAN.md/STATE.md/CLAUDE.md` geschützt; scheitert alles → Rollback; LoopGuard-Serie je (Aufgabe, Dateien)
- review --local: Diff in Blöcken statt gekürzt; ungeprüfte Teile = ISSUES, nie stilles PASS
- `run_command` erbt kein stdin mehr (MCP-Protokoll) und beendet bei Timeout den ganzen Prozessbaum
- MCP-Server akzeptiert nur Projekte mit `.heimdall/` (Gate führt Befehle aus der Projekt-Config aus); Desktop-Eintrag nutzt absoluten Interpreter-Pfad statt `uv`
- Live getestet mit qwen2.5:3b: delegate ok; review liefert Fehlalarme → nur Vorfilter. `qwen2.5-coder:7b` lokal nicht vorhanden und ungetestet

- Phase 7 – KivyMD 2.x statt 1.2: `setup.py` von 1.2.0 trennt am ersten `kivymd/` im Pfad und verliert im uv-Cache alle `.kv`-Dateien
- GUI: Logik nur in `gui/state_adapter.py` (headless getestet), `gui/app.py` rein darstellend; DB-Zugriffe im Prozess per Lock serialisiert; eine Aktion zur Zeit im Hintergrund-Thread
- KV-Widgetnamen dürfen nicht mit Kivys Factory kollidieren (`Line`, `ActionButton`)
- Blocker merken sich ihre LoopGuard-Session, „Behoben“ setzt die Serie mit zurück
- Live mit qwen2.5-coder:7b (CPU, ~4 Token/s): Bugfix und Implementierung gegen vorgegebene Tests je im 1. Versuch grün; selbst geschriebene Tests widersprüchlich → blocked + Rollback; review: Fehlalarm bei korrektem Diff, eingebauter Vergleichsfehler übersehen
- Update-Prüfung (GitHub-API) nur auf Klick
- Dashboard-Nachtrag (2026-12-15): `heimdall gui --shortcut`, Start über das Basis-`pythonw` (venv-Starter öffnet sonst ein Terminal), Neugestaltung mit angedocktem Monitor (`gui/theme.py`, beide Ansichten lesen App-Properties), Projektliste in `%LOCALAPPDATA%/Heimdall/gui.json`, Delegation in der GUI
- Hooks kommen in diesem Repo nur noch vom Plugin (settings-Einträge am 2026-12-15 entfernt); doppelt registriert zählte ein Fehler 2× und erzeugte falsche Blocker
- Phase 8: „eingerichtet“ = eigenes `.heimdall/` (`config.is_project`, schließt das globale `~/.heimdall` aus); sonst Daten unter `~/.heimdall/projects/<name-hash>/`, kein Gate, kein STATE.md, kein Sub-Agent-Vertrag, kein Routing
- Budget, Dedup und Transcript-Cursor global (`budgetdb.py`): DB öffnet erst bei Zugriff; gesperrt → Hook überspringt nach max. ~2 s, der nächste bucht nach. `ingest` läuft in einer Transaktion
- Verbrauch aus Projekt-DBs (≤1.1.1) wird inkrementell übernommen, Marker über feste `db_id` (Pfad wäre bei verschobenen Ordnern falsch)
- ~~Offen: GUI und MCP arbeiten weiter nur mit eingerichteten Projekten~~ → Phase 9

- Phase 9: GUI öffnet jeden Ordner (Unterordner → `find_root`; Home und `~/.heimdall` abgelehnt); Gate, Review, Delegation, Phase/Schritt/Blocker, PLAN-Bestätigung nur eingerichtet (`NEEDS_SETUP`)
- MCP: `Tool.needs_project` für lock/gate/delegate/review/loop; status/budget/trim/rollover/check_handoff auch im globalen Modus (Daten nur unter `~/.heimdall/projects/`)
- Einstellungen (`settings.py`): kuratierte Liste statt freiem TOML-Editor; schreibt nur Heimdall-Dateien, nie pyproject.toml; zeilengenaues Patchen (kein tomlkit → keine neue Dependency), danach `load_config` als Prüfung, sonst Rollback; `.bak`; Hinweis bei Überschreibung durch höhere Ebene; Gate-Werte nur je Projekt
- Budget-Limits speichert die GUI global (ein Kontingent für alle Projekte); Modell-Einstellungen auf der Lokal-Seite ebenso
- „Projekt einrichten“ in der GUI: Hooks standardmäßig aus (kommen vom globalen Plugin, sonst doppelte Zählung), CLAUDE.md-Regeln standardmäßig an
- PLAN.md bestätigen (`plan.confirm`) nur nach Rückfrage; PLAN.md steht derzeit auf „verändert“ (Phase 8/9 nachgetragen) – bewusst nicht automatisch neu gelockt
- GUI-E2E (2026-12-16): `tests/gui_scenario.py` läuft im Unterprozess (Kivy nur einmal pro Prozess), klickt echte Buttons per `dispatch("on_release")`, prüft je Schritt mit Wiederholung bis Zeitlimit; Gegenprobe mit absichtlich falsch verdrahtetem Button schlägt an. Icon per Pillow-Skript erzeugt (nicht im Repo)
- GUI-Check unter Xvfb/Linux (Roboto): Pfeile/Häkchen fehlen dort in der Schrift; unter Windows (Segoe UI) vorhanden. Protokoll nutzt daher „OK/FEHLER“
- Phase 10 – Qt statt Kivy (Nutzerentscheid „Weg B“): Kivy wirkte altbacken und machte Windows-Starts fragil. GUI-Tests jetzt im selben Prozess offscreen; der alte Unterprozess-Weg (`gui_scenario.py`) entfällt. Fluent-Dialoge blenden 100 ms aus, erst dann kommt `accepted` – Tests warten darauf. Qt liest `#RRGGBBAA` als `#AARRGGBB`, daher `rgba()` in Stylesheets. qfluentwidgets schreibt beim Import auf stdout → Import unter `redirect_stdout` (unter pythonw ist stdout None)
- Updates (v1.5.0): Vergleich mit `main` statt mit Releases (es gab keine, daher kam nie eine Meldung). Unter Windows sperrt die laufende GUI ihre DLLs – deshalb aktualisiert ein losgelöster Helfer (Basis-Python, `-I`, importiert nichts aus Heimdall) erst nach dem Beenden und startet neu; Ergebnis über `~/.heimdall/update-result.json`. Aktualisiert wird nur auf Klick, geprüft beim Start (abschaltbar)
- Phase-10-Review (v1.5.1): Plugin-Kopie unter `~/.claude/plugins` wird vom GUI-Update nicht erfasst → doctor-Check `plugin` + Hinweis in der GUI; Sperr-Hinweis bei fehlgeschlagenem Update; Meldungen im Infobereich als Windows-Benachrichtigung

## Nächster Schritt
PR für v1.4.0 mergen, unter Windows `uv sync --extra gui` und `heimdall gui` live testen (Infobereich, Benachrichtigungen, Monitor, Verknüpfung neu anlegen mit `heimdall gui --shortcut`). Release v1.3.0/v1.4.0 von Hand taggen. Zurückgestellt: Lizenz (Fluent-Widgets ist GPLv3), Linux/macOS.

<!-- heimdall:begin -->
## Heimdall (automatisch gepflegt)

**Phase:** –

### Offene Blocker
- keine

### Letzte Schritte
- 2026-12-14 19:24 – Rollover → handoff.md (1170 Zeichen)
- 2026-12-15 07:37 – Rollover → handoff.md (1387 Zeichen)
- 2026-12-15 07:41 – Rollover → handoff.md (1425 Zeichen)
- 2026-12-15 09:30 – Rollover → handoff.md (1476 Zeichen)
- 2026-12-15 14:47 – Rollover → handoff.md (1582 Zeichen)
- 2026-12-15 16:51 – Rollover → handoff.md (1355 Zeichen)
- 2026-12-15 16:53 – Rollover → handoff.md (1192 Zeichen)
- 2026-12-15 17:20 – Rollover → handoff.md (1509 Zeichen)

### Token-Budget (5h)
- Ampel: GRÜN – genutzt 982.8k / 4.00M (25%), verbleibend 3.02M
- Woche: GRÜN – genutzt 4.01M / 28.00M (14%), verbleibend 23.99M, Reset Do 17.12. 16:00
- Burn-Rate: 765.3k/h (Pace 800.0k/h), erschöpft in ~3.9 h
- Stundenscheiben (alt→neu): 0 | 0 | 217.5k | 0 | 765.3k
- Empfehlung: max_parallel_agents=3
<!-- heimdall:end -->
