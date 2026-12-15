"""CLI-Einstieg: `uv run heimdall <command>`.

Exit-Codes: 0 = ok/weiter, 1 = Fehler/Build rot, 2 = SKIP_REVIEW bzw. LoopGuard BLOCKED.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel

from heimdall import contract, doctor
from heimdall.config import TOKEN_KINDS, HeimdallConfig, find_root, load_config
from heimdall.db import connect, utc_now
from heimdall.gate import GateError, build_gate, changed_lines, event_gate, phase_gate
from heimdall.hooks import ALLOW, HookInput, HookOutput, post_tool_use, stop, user_prompt_submit
from heimdall.initconfig import init_config
from heimdall.installer import install
from heimdall.loopguard import LoopGuard
from heimdall.models import GateResult, LoopEvent, LoopStatus
from heimdall.rollover import HANDOFF_NAME, evaluate, rollover_advice, write_handoff
from heimdall.smart import Compressor
from heimdall.state import BudgetLedger, StateStore, budget_lines, estimate_tokens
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
    sub.add_parser("build-gate", help="Nur ruff + pytest (fail-fast)")

    t = sub.add_parser("trim", help="Log kürzen (Datei oder stdin)")
    t.add_argument("file", nargs="?", type=Path)
    t.add_argument("--max-lines", type=int)
    t.add_argument(
        "--smart", action="store_true", help="Lange Fehler-Logs lokal per Ollama verdichten"
    )
    sub.add_parser("stats", help="Bilanz: eingesparte Tokens, Loops, Fallbacks, Gates")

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
        "budget", help="5h-Budget: Ampel, Burn-Rate, max_parallel_agents (aktualisiert STATE.md)"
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
    return p


def _emit(args: argparse.Namespace, model: BaseModel, text: str) -> None:
    print(model.model_dump_json(indent=2) if args.json else text)


def _gate_text(r: GateResult) -> str:
    lines = [r.verdict.value]
    if r.changed_lines is not None:
        lines[0] += f" changed_lines={r.changed_lines} threshold={r.threshold}"
    for c in r.checks:
        if not c.ok:
            lines += [f"[{c.name}] exit={c.exit_code}", c.excerpt]
    return "\n".join(lines)


def _read(file: Path | None) -> str:
    return file.read_text(encoding="utf-8", errors="replace") if file else sys.stdin.read()


def _circuit(cfg: HeimdallConfig) -> Path:
    return cfg.db_file.parent / "ollama.offline"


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
    compress = Compressor.from_config(cfg.trim, cfg.ollama, _circuit(cfg))
    if args.cmd == "build-gate":
        result = build_gate(gcfg, cfg.trim, cfg.root, compress=compress)
    elif args.cmd == "event-gate":
        result = event_gate(gcfg, cfg.root, base=base)
    else:
        result = phase_gate(gcfg, cfg.trim, cfg.root, base=base, compress=compress)
    _emit(args, result, _gate_text(result))
    _record(cfg, compress, args.cmd, result)
    return result.exit_code


def _run_trim(args: argparse.Namespace, cfg: HeimdallConfig) -> int:
    tcfg = cfg.trim
    if args.max_lines is not None:
        tcfg = tcfg.model_validate({**tcfg.model_dump(), "max_lines": args.max_lines})
    compress = (
        Compressor.from_config(tcfg, cfg.ollama, _circuit(cfg))
        if args.smart
        else Compressor.deterministic(tcfg)
    )
    res = compress(_read(args.file))
    _emit(args, res, res.text)
    _record(cfg, compress, "trim")
    return 0


def _hook_output(inp: HookInput, args: argparse.Namespace) -> HookOutput:
    cfg = load_config(find_root(args.root or Path(inp.cwd or Path.cwd())))
    compress = Compressor.from_config(cfg.trim, cfg.ollama, _circuit(cfg))
    result: GateResult | None = None
    n = 0
    if args.hook_cmd == "stop":
        # Gate läuft ohne offene DB, damit parallele Hooks nicht am DuckDB-Lock hängen.
        n = changed_lines(cfg.gate.diff_base, cfg.root)
        if n:
            result = phase_gate(cfg.gate, cfg.trim, cfg.root, compress=compress)
    con = connect(cfg.db_file)
    try:
        ledger = BudgetLedger(con, cfg.budget_limit, settings=cfg.budget)
        guard = LoopGuard(con, cfg.loop_threshold, StateStore(con, cfg.state_path, ledger))
        telemetry = Telemetry(con)
        context = None
        if inp.transcript_path and args.hook_cmd in ("stop", "user-prompt-submit"):
            # Echte Usage (inkl. Cache-Read/Write) ins 5h-Ledger buchen.
            context = ingest(con, ledger, inp.session_id, Path(inp.transcript_path))
        if args.hook_cmd == "stop":
            if result is None:
                return ALLOW
            gate = result
            out = stop(inp, guard, lambda: n, lambda: gate)
            telemetry.record_gate(gate, "hook:stop")
        elif args.hook_cmd == "user-prompt-submit":
            status = evaluate(context, utc_now(), cfg.cache) if context else None
            return user_prompt_submit(status, ledger.status())
        else:
            out = post_tool_use(inp, guard, compress, cfg.budget)
        telemetry.record_trims(compress.results, f"hook:{args.hook_cmd}")
        return out
    finally:
        con.close()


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


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = _parser().parse_args(argv)
    if args.cmd == "hook":
        return _run_hook(args)
    if args.cmd == "doctor":  # vor load_config: ungültige Config ist ein Befund, kein Abbruch
        report = doctor.run(find_root(args.root or Path.cwd()))
        _emit(args, report, doctor.format_report(report))
        return 0 if report.ok else 1
    if args.cmd == "init-config":
        try:
            ic_res = init_config(
                find_root(args.root or Path.cwd()), force=args.force, auto_model=args.auto_model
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
        if args.cmd == "check-handoff":
            res = contract.check(_read(args.file), cfg.budget)
            _emit(args, res, res.text)
            return 0 if res.valid else 2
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
    con = connect(cfg.db_file)
    try:
        ledger = BudgetLedger(con, cfg.budget_limit, settings=cfg.budget)
        state = StateStore(con, cfg.state_path, ledger)

        if args.cmd == "rollover":
            if args.check:
                ctx = latest_context(con)
                if ctx is None:
                    print("Kein Transkript erfasst (Hooks installiert?)")
                    return 0
                cstat = evaluate(ctx, utc_now(), cfg.cache)
                _emit(args, cstat, rollover_advice(cstat) if cstat.rollover else cstat.reason)
                return 2 if cstat.rollover else 0
            handoff_path = cfg.db_file.parent / HANDOFF_NAME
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
            else:
                print(f"OK {state.render()}")
            return 0

        # budget (ohne Unterbefehl = status)
        if args.budget_cmd == "add":
            ledger.add(args.tokens, args.source, estimated=args.estimated, kind=args.kind)
        elif args.budget_cmd == "estimate":
            ledger.add(estimate_tokens(_read(args.file)), args.source, estimated=True)
        s = ledger.status()
        state.render()  # Budget-Block in STATE.md aktualisieren
        _emit(args, s, "\n".join(["Heimdall-Budget (5h)", *budget_lines(s)]))
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
