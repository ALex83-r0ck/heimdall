"""CLI-Einstieg: `uv run heimdall <command>`.

Exit-Codes: 0 = ok/weiter, 1 = Fehler/Build rot, 2 = SKIP_REVIEW bzw. LoopGuard BLOCKED.
"""

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import duckdb
from pydantic import BaseModel

from heimdall import contract, doctor, gui
from heimdall.config import TOKEN_KINDS, HeimdallConfig, find_root, load_config
from heimdall.db import connect, utc_now
from heimdall.delegate import delegate
from heimdall.desktop import install_desktop
from heimdall.evaluation import build_report, format_report
from heimdall.gate import (
    GateError,
    build_gate,
    changed_lines,
    event_gate,
    gate_text,
    in_git_repo,
    phase_gate,
)
from heimdall.gui import projects
from heimdall.gui.shortcut import create_shortcuts
from heimdall.hooks import ALLOW, HookInput, HookOutput, post_tool_use, stop, user_prompt_submit
from heimdall.initconfig import init_config
from heimdall.installer import install
from heimdall.loopguard import LoopGuard
from heimdall.mcp import McpServer
from heimdall.models import (
    BudgetStatus,
    GateResult,
    LoopEvent,
    LoopStatus,
    ModelsReport,
    RoutingDecision,
    SessionContext,
)
from heimdall.review import format_review, review_local
from heimdall.rollover import evaluate, rollover_advice, write_handoff
from heimdall.routing import (
    ROUTING_MODES,
    decide,
    get_mode,
    installed_models,
    pull_missing,
    role_status,
    set_mode,
    wants_local,
)
from heimdall.service import format_status, open_session, status
from heimdall.smart import Compressor
from heimdall.state import (
    BudgetLedger,
    budget_lines,
    estimate_tokens,
    parse_amount,
)
from heimdall.telemetry import Telemetry, format_stats
from heimdall.transcript import ingest, latest_context


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="heimdall", description=__doc__)
    p.add_argument("--root", type=Path, help="Projektwurzel (Default: nächstes pyproject.toml)")
    p.add_argument("--json", action="store_true", help="Ergebnis als JSON ausgeben")
    sub = p.add_subparsers(dest="cmd", required=True)

    for name, help_ in (
        ("gate", "Build-Gate + Event-Gate → REVIEW_READY | SKIP_REVIEW | BUILD_FAILED"),
        ("event-gate", "Nur Diff-Schwelle prüfen"),
    ):
        g = sub.add_parser(name, help=help_)
        g.add_argument("--base", help="Git-Referenz für den Diff (Default aus Config)")
        g.add_argument("--min-lines", type=int, help="Mindestanzahl geänderter Zeilen")
        if name == "gate":
            g.add_argument("--build-only", action="store_true", help="wie build-gate")
    sub.add_parser("build-gate", help="Nur ruff + pytest (fail-fast)")

    t = sub.add_parser("trim", help="Log kürzen (Datei oder stdin)")
    t.add_argument("file", nargs="?", type=Path)
    t.add_argument("--max-lines", type=int)
    t.add_argument(
        "--smart", action="store_true", help="Lange Fehler-Logs lokal per Ollama verdichten"
    )
    sub.add_parser("stats", help="Bilanz: eingesparte Tokens, Loops, Fallbacks, Gates")
    rp = sub.add_parser("report", help="Auswertung: lohnt sich Heimdall? (alle Projekte, Zeitraum)")
    rp.add_argument("--days", type=int, default=7, help="Zeitraum in Tagen (Default 7)")

    loop = sub.add_parser("loop", help="LoopGuard").add_subparsers(dest="loop_cmd", required=True)
    rec = loop.add_parser("record", help="Event erfassen → OK | BLOCKED")
    rec.add_argument("--tool", required=True)
    rec.add_argument("--target", default="")
    rec.add_argument("--error", default="", help="Fehlersignatur ('-' = stdin)")
    prog = loop.add_parser("progress", help="Fortschritt melden (Serie zurücksetzen)")
    for lp in (rec, prog):
        lp.add_argument("--session", default="", help="Claude-Session-ID")

    st = sub.add_parser("state", help="State Tracker").add_subparsers(
        dest="state_cmd", required=True
    )
    st.add_parser("show")
    st.add_parser("render", help="Verwalteten Block in STATE.md aktualisieren")
    st.add_parser("phase").add_argument("name")
    st.add_parser("step").add_argument("text")
    st.add_parser("blocker").add_argument("text")
    st.add_parser("resolve").add_argument("id", type=int)

    bu = sub.add_parser(
        "budget",
        help="Budget (5h + Woche): Ampel, Burn-Rate, max_parallel_agents (aktualisiert STATE.md)",
    ).add_subparsers(dest="budget_cmd")
    add = bu.add_parser("add")
    add.add_argument("tokens", type=int)
    add.add_argument("--source", default="manual")
    add.add_argument("--estimated", action="store_true")
    add.add_argument("--kind", choices=list(TOKEN_KINDS), default="input")
    est = bu.add_parser("estimate", help="Tokens aus Text schätzen und buchen")
    est.add_argument("file", nargs="?", type=Path)
    est.add_argument("--source", default="estimate")
    bu.add_parser("status")
    bs = bu.add_parser("set", help="Verbrauch kalibrieren (externe Claude-Sessions einrechnen)")
    amount = "Gesamtverbrauch jetzt: 120000, 120k, 1.2M oder 45%%"
    bs.add_argument("--5h-used", dest="used_5h", metavar="MENGE", help=amount)
    bs.add_argument("--weekly-used", dest="used_weekly", metavar="MENGE", help=amount)
    bs.add_argument("--clear", action="store_true", help="Kalibrierung entfernen")

    sub.add_parser("status", help="Gesamtstatus: Phase, Ampeln, Routing, Ollama, Blocker")
    mo = sub.add_parser("mode", help="Routing-Modus anzeigen oder setzen")
    mo.add_argument("mode", nargs="?", choices=ROUTING_MODES)
    ml = sub.add_parser("models", help="Ollama-Modellrollen prüfen (fast/coder/review)")
    ml.add_argument("--pull-missing", action="store_true", help="fehlende Modelle herunterladen")

    de = sub.add_parser("delegate", help="Teilpaket lokal per Ollama umsetzen, inkl. Build-Gate")
    de.add_argument("--task", required=True, help="Aufgabe")
    de.add_argument("--files", nargs="+", required=True, help="Dateien, die geändert werden dürfen")
    de.add_argument("--max-retries", type=int, default=2)
    rv = sub.add_parser("review", help="Diff-Review gegen PLAN.md → PASS (0) | ISSUES (2)")
    rv.add_argument("--local", action="store_true", required=True, help="auf Ollama ausführen")
    rv.add_argument("--base", help="Git-Referenz für den Diff (Default aus Config)")
    sub.add_parser("mcp", help="MCP-Server über stdio (Claude Desktop)")
    gu = sub.add_parser("gui", help="Fluent-Kommandozentrale (Extra: `uv sync --extra gui`)")
    gu.add_argument(
        "--shortcut",
        action="store_true",
        help="statt zu starten: Verknüpfung auf Desktop und im Startmenü anlegen (Windows)",
    )

    hk = sub.add_parser("hook", help="Claude-Code-Hook-Adapter (JSON auf stdin)")
    hk.add_argument("hook_cmd", choices=["post-tool-use", "stop", "user-prompt-submit"])

    ro = sub.add_parser("rollover", help="Kompaktes Übergabe-Snapshot nach .heimdall/handoff.md")
    ro.add_argument("--goal", help="Ziel überschreiben (Default: STATE.md 'Aktuelle Phase')")
    ro.add_argument("--next", dest="next_step", help="Nächster Schritt (Default: STATE.md)")
    ro.add_argument("--check", action="store_true", help="Nur Kontext/Cache-Zustand prüfen")

    ch = sub.add_parser("check-handoff", help="Sub-Agent-Rückgabe gegen den Vertrag prüfen")
    ch.add_argument("file", nargs="?", type=Path)

    sub.add_parser("doctor", help="Installation prüfen (Config, Ollama, Hooks, DB, STATE.md)")
    ic = sub.add_parser("init-config", help="Kommentierte .heimdall/config.toml mit Defaults")
    ic.add_argument(
        "--global",
        dest="global_",
        action="store_true",
        help="~/.heimdall/config.toml für alle Projekte statt der Projektdatei",
    )
    ic.add_argument("--force", action="store_true", help="vorhandene Datei überschreiben")
    ic.add_argument(
        "--auto-model",
        action="store_true",
        help="fehlt das Modell und passt genau ein lokales, dieses eintragen",
    )
    ins = sub.add_parser("install", help="Hooks einrichten, .heimdall/ und STATE.md anlegen")
    ins.add_argument(
        "--scope",
        choices=["local", "project"],
        default="local",
        help="local = .claude/settings.local.json, project = .claude/settings.json",
    )
    ins.add_argument("--command", default="uv run heimdall", help="Aufruf-Präfix im Hook")
    ins.add_argument(
        "--with-claude-md",
        action="store_true",
        help="Kompakte Heimdall-Regeln idempotent in CLAUDE.md einfügen (Marker-Block)",
    )
    ins.add_argument(
        "--no-hooks",
        action="store_true",
        help="keine Hooks eintragen (bei Nutzung des Claude-Code-Plugins)",
    )
    ins.add_argument(
        "--desktop",
        action="store_true",
        help="stattdessen den MCP-Server in Claude Desktop registrieren",
    )
    return p


def _emit(args: argparse.Namespace, model: BaseModel, text: str) -> None:
    print(model.model_dump_json(indent=2) if args.json else text)


def _read(file: Path | None) -> str:
    return file.read_text(encoding="utf-8", errors="replace") if file else sys.stdin.read()


def _record(
    cfg: HeimdallConfig,
    compress: Compressor | None,
    origin: str,
    gate: GateResult | None = None,
) -> None:
    """Telemetrie ist Beiwerk: ein Fehler hier ändert nie Ausgabe oder Exit-Code."""
    try:
        con = connect(cfg.db_file)
        try:
            tel = Telemetry(con)
            if compress is not None:
                tel.record_trims(compress.results, origin)
            if gate is not None:
                tel.record_gate(gate, origin)
        finally:
            con.close()
    except Exception as exc:
        print(f"heimdall: Telemetrie übersprungen ({type(exc).__name__})", file=sys.stderr)


def _run_gate(args: argparse.Namespace, cfg: HeimdallConfig) -> int:
    gcfg = cfg.gate
    if getattr(args, "min_lines", None) is not None:
        gcfg = gcfg.model_copy(update={"min_changed_lines": args.min_lines})
    base = getattr(args, "base", None)
    compress = Compressor.from_config(cfg.trim, cfg.ollama, cfg.circuit_file)
    if args.cmd == "build-gate" or getattr(args, "build_only", False):
        result = build_gate(gcfg, cfg.trim, cfg.root, compress=compress)
    elif args.cmd == "event-gate":
        result = event_gate(gcfg, cfg.root, base=base)
    else:
        result = phase_gate(gcfg, cfg.trim, cfg.root, base=base, compress=compress)
    _emit(args, result, gate_text(result))
    _record(cfg, compress, args.cmd, result)
    return result.exit_code


def _run_trim(args: argparse.Namespace, cfg: HeimdallConfig) -> int:
    tcfg = cfg.trim
    if args.max_lines is not None:
        tcfg = tcfg.model_validate({**tcfg.model_dump(), "max_lines": args.max_lines})
    compress = (
        Compressor.from_config(tcfg, cfg.ollama, cfg.circuit_file)
        if args.smart
        else Compressor.deterministic(tcfg)
    )
    res = compress(_read(args.file))
    _emit(args, res, res.text)
    _record(cfg, compress, "trim")
    return 0


def _changes(cfg: HeimdallConfig) -> int:
    """Geänderte Zeilen; ohne Einrichtung oder Git-Repo läuft kein Gate."""
    if not cfg.managed:
        return 0
    try:
        return changed_lines(cfg.gate.diff_base, cfg.root)
    except GateError:
        if in_git_repo(cfg.root):
            raise
        return 0


def _hook_output(inp: HookInput, args: argparse.Namespace) -> HookOutput:
    cfg = load_config(find_root(args.root or Path(inp.cwd or Path.cwd())))
    compress = Compressor.from_config(cfg.trim, cfg.ollama, cfg.circuit_file)
    gate: GateResult | None = None
    n = 0
    if args.hook_cmd == "stop":
        # Gate läuft ohne offene DB, damit parallele Hooks nicht am DuckDB-Lock hängen.
        n = _changes(cfg)
        if n:
            gate = phase_gate(cfg.gate, cfg.trim, cfg.root, compress=compress)
    with open_session(cfg) as s:
        telemetry = Telemetry(s.con)
        guard = LoopGuard(s.con, cfg.loop_threshold, s.state if cfg.managed else None)
        if args.hook_cmd == "post-tool-use":
            out = post_tool_use(inp, guard, compress, cfg.budget, managed=cfg.managed)
            telemetry.record_trims(compress.results, "hook:post-tool-use")
            return out
        context: SessionContext | None = None
        budget: BudgetStatus | None = None
        try:
            if inp.transcript_path:
                # Echte Usage (inkl. Cache-Read/Write) ins gemeinsame Budget buchen.
                transcript = Path(inp.transcript_path)
                context = ingest(
                    s.ledger.con, s.ledger, inp.session_id, transcript, project=cfg.slug
                )
            if args.hook_cmd == "user-prompt-submit":
                budget = s.ledger.status()
        except duckdb.IOException:
            pass  # Budget-DB durch andere Sessions belegt: der nächste Hook bucht alles nach
        if args.hook_cmd == "stop":
            if gate is None:
                return ALLOW
            result = gate
            out = stop(inp, guard, lambda: n, lambda: result)
            telemetry.record_gate(result, "hook:stop")
            telemetry.record_trims(compress.results, "hook:stop")
            return out
        mode = get_mode(s.con)
    if budget is None:
        return ALLOW
    cstat = evaluate(context, utc_now(), cfg.cache) if context else None
    route: RoutingDecision | None = None
    level = budget.effective_status
    if cfg.managed and wants_local(mode, level):  # Ollama nur fragen, wenn lokal geroutet wird
        installed = installed_models(cfg.ollama, circuit=cfg.circuit_file)
        route = decide(mode, level, role_status(cfg.ollama, installed))
    return user_prompt_submit(cstat, budget, route, cfg)


def _run_hook(args: argparse.Namespace) -> int:
    try:
        out = _hook_output(HookInput.model_validate_json(sys.stdin.read() or "{}"), args)
    except Exception as exc:  # Ein Hook darf Claude nie durch einen Absturz blockieren.
        print(f"heimdall hook: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if out.stdout:
        print(out.stdout)
    if out.stderr:
        print(out.stderr, file=sys.stderr)
    return out.exit_code


def _run_mcp(args: argparse.Namespace) -> int:
    root = find_root(args.root or Path.cwd())
    # Das Protokoll bekommt eine eigene Kopie von stdout; verirrte Ausgaben gehen nach stderr.
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", newline="\n") as out:
        sys.stdout = sys.stderr
        try:
            McpServer(root).serve(sys.stdin, out)
        finally:
            sys.stdout = sys.__stdout__
    return 0


def _run_gui(args: argparse.Namespace, cfg: HeimdallConfig) -> int:
    # Ohne --root und außerhalb eines Projekts: zuletzt geöffnetes Projekt.
    root = cfg.root if args.root or cfg.managed else None
    if not args.shortcut:
        gui.launch(root)
        return 0
    if not gui.available():
        raise ValueError(gui.MISSING_EXTRA)
    links = create_shortcuts()
    if cfg.managed:
        projects.remember(cfg.root)
    print("\n".join(f"OK {link}" for link in links))
    return 0


def _run_models(args: argparse.Namespace, cfg: HeimdallConfig) -> int:
    roles = role_status(cfg.ollama, installed_models(cfg.ollama))
    pulled: list[str] = []
    if args.pull_missing and any(r.status == "MISSING" for r in roles):
        pulled = pull_missing(cfg.ollama, roles, lambda line: print(line, file=sys.stderr))
        roles = role_status(cfg.ollama, installed_models(cfg.ollama))
    report = ModelsReport(roles=roles, pulled=pulled)
    lines = [f"{r.status:<8} {r.role:<13} {r.model}" for r in roles]
    if any(r.status == "MISSING" for r in roles):
        lines.append("→ `heimdall models --pull-missing`")
    _emit(args, report, "\n".join(lines))
    return 0 if report.ready else 1


def _run_mode(args: argparse.Namespace, cfg: HeimdallConfig) -> int:
    with open_session(cfg) as s:
        mode = set_mode(s.con, args.mode) if args.mode else get_mode(s.con)
    print(json.dumps({"routing_mode": mode}) if args.json else f"routing_mode={mode}")
    return 0


def _budget_set(args: argparse.Namespace, ledger: BudgetLedger) -> None:
    if not (args.used_5h or args.used_weekly or args.clear):
        raise ValueError("budget set: --5h-used, --weekly-used oder --clear angeben")
    # Erst alles prüfen, dann schreiben.
    used_5h = parse_amount(args.used_5h, ledger.limit("5h")) if args.used_5h else None
    weekly = parse_amount(args.used_weekly, ledger.limit("weekly")) if args.used_weekly else None
    if args.clear:
        ledger.clear_calibration()
    if used_5h is not None:
        ledger.calibrate("5h", used_5h)
    if weekly is not None:
        ledger.calibrate("weekly", weekly)


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = _parser().parse_args(argv)
    if args.cmd == "hook":
        return _run_hook(args)
    if args.cmd == "mcp":
        return _run_mcp(args)
    if args.cmd == "doctor":  # vor load_config: ungültige Config ist ein Befund, kein Abbruch
        report = doctor.run(find_root(args.root or Path.cwd()))
        _emit(args, report, doctor.format_report(report))
        return 0 if report.ok else 1
    if args.cmd == "init-config":
        try:
            ic_res = init_config(
                find_root(args.root or Path.cwd()),
                force=args.force,
                auto_model=args.auto_model,
                global_=args.global_,
            )
        except ValueError as exc:
            print(f"heimdall: {exc}", file=sys.stderr)
            return 1
        state = "geschrieben" if ic_res.written else "unverändert"
        text = f"OK {ic_res.path} {state} (Modell: {ic_res.active_model}, {ic_res.model.status})"
        if ic_res.backup:
            text += f"\nBackup: {ic_res.backup}"
        if ic_res.hint:
            text += f"\n→ {ic_res.hint}"
        _emit(args, ic_res, text)
        return 0
    try:
        cfg = load_config(find_root(args.root or Path.cwd()))
        if args.cmd in ("gate", "build-gate", "event-gate"):
            return _run_gate(args, cfg)
        if args.cmd == "trim":
            return _run_trim(args, cfg)
        if args.cmd == "gui":
            return _run_gui(args, cfg)
        if args.cmd == "report":
            known = [*projects.recent(), cfg.root]
            rep_ = build_report(args.days, known, loop_threshold=cfg.loop_threshold)
            _emit(args, rep_, format_report(rep_))
            return 0
        if args.cmd == "status":
            rep = status(cfg)
            _emit(args, rep, format_status(rep))
            return 0
        if args.cmd == "mode":
            return _run_mode(args, cfg)
        if args.cmd == "models":
            return _run_models(args, cfg)
        if args.cmd == "delegate":
            dres = delegate(cfg, args.task, args.files, max_retries=args.max_retries)
            _emit(args, dres, dres.text)
            return 0 if dres.status == "done" else 2
        if args.cmd == "review":
            rres = review_local(cfg, base=args.base)
            _emit(args, rres, format_review(rres))
            return 0 if rres.verdict == "PASS" else 2
        if args.cmd == "check-handoff":
            res = contract.check(_read(args.file), cfg.budget)
            _emit(args, res, res.text)
            return 0 if res.valid else 2
        if args.cmd == "install" and args.desktop:
            desk = install_desktop(cfg)
            text = f"OK {desk.config_path} changed={desk.changed}"
            if desk.backup:
                text += f"\nBackup: {desk.backup}"
            if desk.changed:
                text += "\n→ Claude Desktop vollständig beenden und neu starten"
            _emit(args, desk, text)
            return 0
        if args.cmd == "install":
            inst = install(cfg, args.scope, args.command, args.with_claude_md, not args.no_hooks)
            _emit(
                args,
                inst,
                f"OK settings={inst.settings_path} changed={inst.settings_changed}"
                f" gitignore_changed={inst.gitignore_changed} state={inst.state_path}"
                f" claude_md_changed={inst.claude_md_changed}",
            )
            return 0
        return _run_stateful(args, cfg)
    except (GateError, ValueError) as exc:
        print(f"heimdall: {exc}", file=sys.stderr)
        return 1


def _run_stateful(args: argparse.Namespace, cfg: HeimdallConfig) -> int:
    with open_session(cfg) as session:
        con, ledger, state = session

        if args.cmd == "rollover":
            if args.check:
                ctx = latest_context(ledger.con, cfg.slug)
                if ctx is None:
                    print("Kein Transkript erfasst (Hooks installiert?)")
                    return 0
                cstat = evaluate(ctx, utc_now(), cfg.cache)
                _emit(args, cstat, rollover_advice(cstat, cfg) if cstat.rollover else cstat.reason)
                return 2 if cstat.rollover else 0
            handoff_path = cfg.handoff_file
            text = write_handoff(
                con,
                state,
                cfg.state_path,
                handoff_path,
                cfg.root,
                cfg.cache,
                goal=args.goal,
                next_step=args.next_step,
            )
            print(
                text
                if not args.json
                else json.dumps({"path": str(handoff_path), "chars": len(text)})
            )
            return 0

        if args.cmd == "stats":
            summary = Telemetry(con).stats(cfg.loop_threshold, ledger)
            _emit(args, summary, format_stats(summary))
            return 0

        if args.cmd == "loop":
            guard = LoopGuard(con, cfg.loop_threshold, state)
            if args.loop_cmd == "progress":
                guard.progress(args.session)
                print("OK progress")
                return 0
            error = sys.stdin.read() if args.error == "-" else args.error
            verdict = guard.record(
                LoopEvent(
                    tool_name=args.tool,
                    target=args.target,
                    error_signature=error,
                    session=args.session,
                )
            )
            _emit(
                args, verdict, f"{verdict.status.value} streak={verdict.streak}/{verdict.threshold}"
            )
            return 2 if verdict.status is LoopStatus.BLOCKED else 0

        if args.cmd == "state":
            match args.state_cmd:
                case "phase":
                    state.set_phase(args.name)
                case "step":
                    state.add_step(args.text)
                case "blocker":
                    state.add_blocker(args.text)
                case "resolve":
                    if not state.resolve_blocker(args.id):
                        raise ValueError(f"kein offener Blocker #{args.id}")
            if args.state_cmd == "show":
                _emit(args, state.snapshot(), state.render_block())
            elif cfg.managed:
                print(f"OK {state.render()}")
            else:
                print("OK gespeichert (STATE.md erst nach `heimdall install`)")
            return 0

        # budget (ohne Unterbefehl = status)
        if args.budget_cmd == "add":
            ledger.add(args.tokens, args.source, estimated=args.estimated, kind=args.kind)
        elif args.budget_cmd == "estimate":
            ledger.add(estimate_tokens(_read(args.file)), args.source, estimated=True)
        elif args.budget_cmd == "set":
            _budget_set(args, ledger)
        s = ledger.status()
        state.render()  # Budget-Block in STATE.md aktualisieren
        _emit(args, s, "\n".join(["Heimdall-Budget (5h + Woche)", *budget_lines(s)]))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
