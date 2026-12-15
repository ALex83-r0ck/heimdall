## Heimdall – Arbeitsregeln (kompakt)

- **Phase-Gate:** Phasen nur über `heimdall gate` abschließen: erst ruff + pytest (grün), dann Review nur bei relevantem Diff. Nie ein Review starten, solange Linter oder Tests rot sind.
- **Loop-Breaker:** Gleicher Fehler oder gleiche Änderung 2× ohne Fortschritt → abbrechen, Blocker in `STATE.md`, an den Nutzer eskalieren.
- **Sub-Agents:** höchstens so viele parallel, wie `heimdall budget status` empfiehlt (Standard 2–3). Rückgabe ≤250 Tokens als `STATUS:` done|blocked, `FILES:`, `DELTA:` (2–4 Punkte), `BLOCKER:`.
- **Deterministisch vor LLM:** Suche, Zählen, Lint und Tests über CLI-Tools (`rg`, `git diff`, `uv run pytest`), nicht über Sub-Agents.
- **Ingress-Diät:** keine ungekürzten Logs oder ganzen Dateien in den Verlauf; bei Bedarf `heimdall trim`.
- **Rollover:** Meldet Heimdall Rollover (großer Kontext, kalter Cache), `heimdall rollover` ausführen und in einer neuen Session mit `.heimdall/handoff.md` weitermachen.
- **State:** Stand in `STATE.md` pflegen; den Block zwischen den `heimdall:begin/end`-Markern verwaltet Heimdall selbst.
- **Hybrid-Routing:** Meldet Heimdall `Routing LOKAL`, klar umrissene Teilpakete über `heimdall delegate --task "…" --files …` und Diff-Reviews über `heimdall review --local` ausführen. Lokale Review-Funde vor einem Fix selbst prüfen.
