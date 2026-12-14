# STATE

## Aktuelle Phase
Phase 2 – Hook-Integration (Scope wartet auf Freigabe)

## Abgeschlossen
- Phase 0 – Bootstrap: uv-Projekt (`src/heimdall`), ruff/pytest/mypy, CLAUDE.md, README
- Phase 1 – Kern-Toolkit: State & Budget Tracker, LoopGuard, Phase-Gate CLI, Ingress-Trimmer (Review bestanden)

## Phasenplan
| Phase | Inhalt | Status |
|---|---|---|
| 0 | Bootstrap & Gate-Tooling | ✅ |
| 1 | State/Budget, LoopGuard, Gate-CLI, Trimmer | ✅ |
| 2 | Claude-Code-Hooks (PostToolUse → loop record/trim, Stop → gate), Hook-Installer | ⏳ Vorschlag |
| 3 | Lokale Ollama-Triage/Embeddings für Logs & Fehlersignaturen | – |

## Entscheidungen
- CLI via argparse (keine neue Dependency); Exit-Codes: 0 ok, 1 Fehler/Build rot, 2 SKIP_REVIEW bzw. BLOCKED (passt zu Claude-Code-Hook-Semantik „exit 2 = blockieren“)
- Build-Gate fail-fast (ruff → pytest), Fehlerausgabe läuft durch den Trimmer
- Event-Gate zählt `git diff --numstat <base>` + ungetrackte Textdateien; Default-Schwelle 15 Zeilen
- LoopGuard: Hash aus (tool, target, error) mit normalisierten Hex-Adressen/Whitespace; Serie nur bei direkt aufeinanderfolgenden Events; `loop progress` setzt zurück; Blocker wird einmal pro Serie geschrieben
- STATE.md: Heimdall pflegt nur den Block zwischen `<!-- heimdall:begin/end -->`, Rest bleibt manuell
- DuckDB-Ledger unter `.heimdall/` (gitignored); Token-Pace = Budget/5 pro Stunde
- Konfiguration über `[tool.heimdall]` in pyproject.toml
- Offen (bekannt): Event-Gate scheitert mit Exit 1 in Repos ohne HEAD-Commit

## Nächster Schritt
Nutzer bestätigt/präzisiert Scope für Phase 2.
