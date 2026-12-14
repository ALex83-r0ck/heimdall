# STATE

## Aktuelle Phase
Phase 1 – Spezifikation (blockiert: Produktziel/Scope von Heimdall fehlt)

## Abgeschlossen
- Phase 0 – Bootstrap: uv-Projekt (`src/heimdall`), ruff/pytest/mypy, Smoke-Test, CLAUDE.md, README, Remote `origin`

## Phasenplan
| Phase | Inhalt | Status |
|---|---|---|
| 0 | Bootstrap & Gate-Tooling | ✅ |
| 1 | Spezifikation: Ziel, Module, Akzeptanzkriterien | ⏳ wartet auf Nutzer |
| 2+ | Wird nach Phase 1 festgelegt | – |

## Entscheidungen
- Layout: `src/`-Layout, Build-Backend `uv_build`
- mypy strict; ruff-Regeln E,F,I,B,UP,SIM; Zeilenlänge 100

## Nächster Schritt
Nutzer liefert Produktbeschreibung → Phase 1 in Teilpakete zerlegen.
