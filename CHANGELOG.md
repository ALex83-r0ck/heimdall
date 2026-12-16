# Changelog

Format nach [Keep a Changelog](https://keepachangelog.com/de/1.1.0/), Versionen nach SemVer.

## [1.5.1] – 2026-12-16

### Behoben

- Das GUI-Update erneuerte nur den Checkout, nicht die Plugin-Kopie, mit der Claude Code die Hooks
  ausführt – die Hooks liefen unbemerkt alt weiter. `heimdall doctor` und die GUI (Updates, nach
  einem Update) melden jetzt ein veraltetes Plugin und sagen, wie es aktualisiert wird.
- Scheitert ein Update an einer gesperrten Datei (z. B. MCP-Server von Claude Desktop läuft), nennt
  die GUI die Ursache statt nur „fehlgeschlagen“.
- Meldungen, während Heimdall nur im Infobereich läuft, kommen als Windows-Benachrichtigung statt
  unsichtbar in einem versteckten Fenster.

## [1.5.0] – 2026-12-16

### Neu

- **Updates aus der GUI:** Einstellungen → Updates prüft bei GitHub (beim Start automatisch,
  abschaltbar) und meldet neue Versionen im Fenster und im Infobereich. „Jetzt aktualisieren“
  schließt Heimdall, aktualisiert im Hintergrund (`git pull --ff-only` + `uv sync --extra gui` im
  Git-Checkout, `uv tool install --force …` als uv-Tool) und startet neu; das Protokoll steht danach
  unter Aktivität.

### Behoben

- Die Update-Prüfung fragte nach GitHub-Releases, die es nicht gab, und meldete deshalb nie ein
  Update. Sie vergleicht jetzt mit dem Stand auf `main` (Checkout: neue Commits, uv-Tool: Version).

## [1.4.0] – 2026-12-16

### Geändert

- **GUI neu mit PySide6 und Fluent-Widgets** statt Kivy/KivyMD: Windows-11-Optik mit System-Farbschema
  und Akzentfarbe, Meldungen oben rechts, eigene Seite „Aktivität“, Arbeit im Hintergrund-Thread.
  Alle Funktionen aus 1.3.0 bleiben erhalten.
- Extra `gui` installiert jetzt `pyside6-fluent-widgets` (zieht PySide6 nach); Kivy entfällt.
- GUI-Klicktests laufen im selben Prozess mit `QT_QPA_PLATFORM=offscreen`, ohne Xvfb.

### Neu

- **Infobereich der Taskleiste:** Schließen legt Heimdall dorthin; Windows-Benachrichtigung, wenn die
  Ampel schlechter wird, ein Rollover empfohlen ist oder ein neuer Blocker auftaucht.
- Farbschema wählbar (wie Windows, dunkel, hell); wird gemerkt.
- **`heimdall report`:** Auswertung der letzten Tage mit festen Schwellen – lohnt sich Log-Kürzung,
  LoopGuard, Phase-Gate, lokale Delegation? Auch in der GUI unter Werkzeuge.

## [1.3.0] – 2026-12-16

### Neu

- **GUI als vollständige Kommandozentrale:** Navigationsleiste mit Übersicht, Budget, Lokal, Phase,
  Werkzeuge und Einstellungen; Aktivitätsprotokoll statt einzeiliger Ausgabe.
- **Einstellungen ohne Texteditor** (`heimdall.settings`): Limits, Reset, Ampel, Agenten,
  Ollama-Modelle, Kontext, LoopGuard, Gate – global oder je Projekt, kommentarerhaltend, mit
  Backup, Validierung und Hinweis, wenn eine höhere Ebene den Wert überschreibt.
- GUI: Phase setzen, Schritte und Blocker eintragen, PLAN.md bestätigen, Build-only-Gate,
  LoopGuard zurücksetzen, Abgleich entfernen, Übergabe mit Ziel/nächstem Schritt, Log kürzen,
  Sub-Agent-Rückgabe prüfen, Status und Bilanz, Projekt einrichten, `init-config`,
  Claude-Desktop-Eintrag, Verknüpfung, Ollama neu prüfen.
- Nordisches Icon: Rundschild mit Eisenrand und Nieten, Hagalaz-Rune ᚺ (H für Heimdall), 16–256 px.
- GUI-Ende-zu-Ende-Tests: die echte Kivy-App wird in 18 Schritten per Klick durchgespielt
  (`tests/test_gui_app.py`, Marker `gui`).
- Windows-CI (GitHub Actions): ruff, Format, mypy und pytest inkl. GUI-Klicktest bei jedem PR.

### Geändert

- GUI und MCP öffnen auch nicht eingerichtete Ordner (globaler Modus). Gate, Review, Delegation,
  LoopGuard-Meldungen und PLAN-Lock bleiben eingerichteten Projekten vorbehalten.
- Ohne Limit zeigen die Ringe „–“ statt eines irreführenden „0 % · Im Rahmen“.
- Routing-Text bei „Nur lokal“ ohne erreichbares Ollama: „Lokal gewählt, läuft aber in der Cloud …“.

## [1.2.0] – 2026-12-15

### Neu

- **Globaler Modus:** Das Plugin wird einmal installiert und gilt für alle Projekte. In nicht
  eingerichteten Ordnern wirken Budget, Rollover-Hinweis, LoopGuard und Trimmer, ohne dort Dateien
  anzulegen. Build-Gate, `STATE.md` und Blocker laufen nur in Projekten mit `.heimdall/`.
- **Gemeinsames Budget** aller Projekte in `~/.heimdall/`. Bisheriger Verbrauch wird übernommen.
- `~/.heimdall/config.toml` für alle Projekte (`heimdall init-config --global`); Projektwerte haben
  Vorrang. `HEIMDALL_HOME` verlegt den Ordner.
- Übergaben ohne Einrichtung liegen in `~/.heimdall/handoffs/`.
- **`heimdall gui --shortcut`:** Symbol auf dem Desktop und im Startmenü (Windows), Start ohne
  Konsole; Startfehler erscheinen als Meldungsfenster.
- GUI öffnet außerhalb eines Projekts das zuletzt genutzte; „Projekt wechseln“ listet bekannte Projekte.
- **Angedockter Monitor:** schmale Ansicht am Bildschirmrand, bleibt im Vordergrund.
- GUI: „Aufgabe lokal delegieren“.

### Geändert

- `doctor` prüft zusätzlich das gemeinsame Budget und akzeptiert nicht eingerichtete Projekte.
- Stop-Hook in eingerichteten Ordnern ohne Git-Repo endet ohne Fehler.
- GUI neu gestaltet: Ringanzeigen, Verbrauch pro Stunde, Systemschrift, alles ohne Scrollen.

## [1.1.1] – 2026-12-15

### Behoben

- `delegate`: Dateien bis 200 Zeilen darf das Modell komplett neu schreiben; vorher scheiterten
  Aufgaben mit `qwen2.5-coder:7b` am Suchen/Ersetzen-Format.
- `delegate`: Ein wirkungsloser Edit verdeckt den eigentlichen Gate-Fehler nicht mehr.

### Geändert

- `delegate` nennt im Bericht je Datei die Zeilenbilanz (`+12/−1`).

## [1.1.0] – 2026-12-15

Erstes veröffentlichtes Release.

### Neu

- **Wochenbudget:** 7-Tage-Fenster mit festem Reset neben dem rollierenden 5h-Fenster. Die
  strengere Ampel bestimmt `effective_status` und `max_parallel_agents`.
- **`heimdall budget set`:** Verbrauch externer Claude-Sessions einrechnen (Tokens oder Prozent).
- **Hybrid-Routing:** `heimdall mode hybrid_auto | cloud_only | local_only`. Bei Gelb/Rot lenkt
  der Prompt-Hook auf lokale Modelle, sofern diese vorhanden sind.
- **Modellrollen:** `fast_model`, `coder_model`, `review_model`; `heimdall models --pull-missing`.
- **`heimdall delegate`:** Teilpakete lokal umsetzen, mit Build-Gate, Retry, Rollback und LoopGuard.
- **`heimdall review --local`:** Diff-Review gegen die Akzeptanzkriterien aus `PLAN.md`.
- **Claude Desktop:** MCP-Server `heimdall mcp` mit zehn Tools, `heimdall install --desktop`.
- **`heimdall gui`:** KivyMD-Kommandozentrale (Extra `gui`).
- **`heimdall status`** und `heimdall gate --build-only`.

### Geändert

- `ollama.model` heißt jetzt `ollama.fast_model`; der alte Name funktioniert weiter.
- Cloud-Modelle von Ollama (`…-cloud`) werden in der Konfiguration abgelehnt.
- Gebuchte Nachrichten werden 8 Tage statt 24 Stunden gemerkt, passend zum Wochenfenster.

### Behoben

- Gate-Befehle erben kein stdin mehr und werden bei Zeitüberschreitung samt Kindprozessen beendet.

### Bekannte Einschränkungen

- KivyMD 1.2.0 lässt sich mit `uv` nicht nutzen (Paketierungsfehler); benötigt wird 2.x.
- Unter Linux und macOS baut das GUI-Extra `pycairo` aus dem Quellcode (Cairo-Header nötig).
- Kleine Review-Modelle melden Fehlalarme; `review --local` ist ein Vorfilter.
- Getestet unter Windows 11; Linux und macOS sind ungetestet.
