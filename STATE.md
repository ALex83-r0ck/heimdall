# STATE

## Aktuelle Phase
Phase 4 – offen (Scope wartet auf Nutzer)

## Abgeschlossen
- Phase 0 – Bootstrap: uv-Projekt (`src/heimdall`), ruff/pytest/mypy, CLAUDE.md, README
- Phase 1 – Kern-Toolkit: State & Budget Tracker, LoopGuard, Phase-Gate CLI, Ingress-Trimmer (Review bestanden)
- Phase 2 – Claude-Code-Hooks (PostToolUse/PostToolUseFailure/Stop), `heimdall install`, Fix für Repos ohne Commit (Review bestanden)
- Phase 3 – Lokale Ollama-Vorauswertung, semantische Signaturen, Telemetrie + `heimdall stats` (Review bestanden)

## Phasenplan
| Phase | Inhalt | Status |
|---|---|---|
| 0 | Bootstrap & Gate-Tooling | ✅ |
| 1 | State/Budget, LoopGuard, Gate-CLI, Trimmer | ✅ |
| 2 | Claude-Code-Hooks, Installer, Fix Repos ohne Commit | ✅ |
| 3 | Ollama-Vorauswertung, semantische Signatur, Telemetrie/stats | ✅ |
| 4 | offen | – |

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
- Bekannt: Wechselt die Signaturquelle zwischen zwei Läufen (Ollama ↔ Fallback), erkennt der LoopGuard die Wiederholung nicht

## Nächster Schritt
Nutzer legt Scope für Phase 4 fest.
