import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from heimdall.config import HeimdallConfig
from heimdall.desktop import config_path, install_desktop
from heimdall.mcp import PROTOCOL_VERSIONS, TOOLS, McpServer
from heimdall.service import open_session
from tests.fakes import make_project


@pytest.fixture
def cfg(tmp_path: Path) -> HeimdallConfig:
    cfg = make_project(tmp_path, "ollama.enabled = false\n")
    with open_session(cfg):
        pass
    return cfg


def _request(method: str, params: Any = None, request_id: int = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


def _call(cfg: HeimdallConfig, name: str, **arguments: Any) -> tuple[str, bool]:
    params = {"name": name, "arguments": arguments}
    answer = McpServer(cfg.root).handle(_request("tools/call", params))
    assert answer is not None
    result = answer["result"]
    return result["content"][0]["text"], result["isError"]


def test_initialize_negotiates_version(cfg: HeimdallConfig) -> None:
    server = McpServer(cfg.root)
    for wanted, got in (("2025-03-26", "2025-03-26"), ("1999-01-01", PROTOCOL_VERSIONS[0])):
        answer = server.handle(_request("initialize", {"protocolVersion": wanted}))
        assert answer is not None and answer["result"]["protocolVersion"] == got
        assert "tools" in answer["result"]["capabilities"]
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_tools_list_has_all_specified_tools(cfg: HeimdallConfig) -> None:
    answer = McpServer(cfg.root).handle(_request("tools/list"))
    assert answer is not None
    tools = {t["name"]: t for t in answer["result"]["tools"]}
    suffixes = (
        "status brainstorm_lock gate delegate review_local loop_record trim budget rollover"
        " check_handoff"
    )
    assert set(tools) == {f"heimdall_{s}" for s in suffixes.split()} == set(TOOLS)
    assert all(t["inputSchema"]["type"] == "object" and t["description"] for t in tools.values())


def test_tool_calls(cfg: HeimdallConfig) -> None:
    plan = {
        "goal": "g",
        "stack": ["Python"],
        "gate_commands": ["pytest"],
        "phases": [{"name": "A", "acceptance": ["ok"]}],
    }
    assert _call(cfg, "heimdall_brainstorm_lock", plan=plan)[1] is False
    assert "existiert bereits" in _call(cfg, "heimdall_brainstorm_lock", plan=plan)[0]
    text, error = _call(cfg, "heimdall_status")
    assert not error and "PLAN.md: gelockt" in text and "hybrid_auto" in text

    text, error = _call(cfg, "heimdall_gate")
    assert error and text.startswith("BUILD_FAILED")
    (cfg.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    text, error = _call(cfg, "heimdall_gate", build_only=True)
    assert not error and text == "BUILD_OK"

    assert "STATUS: blocked" in _call(cfg, "heimdall_delegate", task="t", files=["calc.py"])[0]
    assert _call(cfg, "heimdall_review_local")[1] is True  # Ollama deaktiviert → Fehler, kein PASS
    assert _call(cfg, "heimdall_loop_record", tool="X", error="e")[0].startswith("OK")
    assert _call(cfg, "heimdall_loop_record", tool="X", error="e")[0].startswith("BLOCKED")
    assert _call(cfg, "heimdall_trim", text="a\nb") == ("a\nb", False)
    assert "Woche" in _call(cfg, "heimdall_budget")[0]
    assert "# Heimdall Handoff" in _call(cfg, "heimdall_rollover", next_step="weiter")[0]
    assert (cfg.root / ".heimdall" / "handoff.md").is_file()
    assert _call(cfg, "heimdall_check_handoff", text="quatsch")[1] is True


def test_errors(cfg: HeimdallConfig, tmp_path_factory: pytest.TempPathFactory) -> None:
    server = McpServer(cfg.root)
    for message, code in [
        (_request("gibt/es/nicht"), -32601),
        (_request("tools/call", {"name": "nope"}), -32602),
        ({"id": 1, "method": "ping"}, -32600),
        ([], -32600),
    ]:
        answer = server.handle(message)
        assert answer is not None and answer["error"]["code"] == code
    assert "task" in _call(cfg, "heimdall_delegate", files=["x"])[0]
    foreign = tmp_path_factory.mktemp("fremd")
    assert "heimdall install" in _call(cfg, "heimdall_gate", project=str(foreign))[0]
    text, error = _call(cfg, "heimdall_budget", project=str(foreign))  # globaler Modus
    assert not error and "Ampel" in text and list(foreign.iterdir()) == []
    assert "kein Ordner" in _call(cfg, "heimdall_status", project=str(foreign / "x"))[0]
    assert "absoluter Pfad" in _call(cfg, "heimdall_gate", project="relativ")[0]


def test_serve_handles_parse_errors_and_batches(cfg: HeimdallConfig) -> None:
    batch = [_request("ping", request_id=7), {"jsonrpc": "2.0", "method": "notifications/x"}]
    out = io.StringIO()
    McpServer(cfg.root).serve(io.StringIO("{kaputt\n\n" + json.dumps(batch) + "\n"), out)
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    assert answers[0]["error"]["code"] == -32700
    assert answers[1] == [{"jsonrpc": "2.0", "id": 7, "result": {}}]


def test_stdio_subprocess_end_to_end(cfg: HeimdallConfig) -> None:
    """Echter Prozess wie in Claude Desktop; das Gate darf das Protokoll-stdin nicht anfassen."""
    messages = [
        _request("initialize", {"protocolVersion": "2025-06-18"}, 1),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _request("tools/call", {"name": "heimdall_gate", "arguments": {}}, 2),
        _request("tools/call", {"name": "heimdall_trim", "arguments": {"text": "Grüße – ✓"}}, 3),
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "heimdall", "--root", str(cfg.root), "mcp"],
        input="".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages).encode(),
        capture_output=True,
        timeout=60,
        cwd=cfg.root.parent,
    )
    assert proc.returncode == 0, proc.stderr
    answers = {a["id"]: a for a in map(json.loads, proc.stdout.decode().splitlines())}
    assert set(answers) == {1, 2, 3}
    assert "BUILD_FAILED" in answers[2]["result"]["content"][0]["text"]
    assert answers[3]["result"]["content"][0]["text"] == "Grüße – ✓"


# --- Claude Desktop -----------------------------------------------------------------------


def test_config_path_per_platform() -> None:
    home = Path("/h")
    name = "claude_desktop_config.json"
    assert config_path("win32", {"APPDATA": "/r"}, home) == Path("/r/Claude") / name
    assert config_path("linux", {}, home) == Path("/h/.config/Claude") / name
    mac = Path("/h/Library/Application Support/Claude")
    assert config_path("darwin", {}, home) == mac / name


def test_desktop_install_is_idempotent_and_keeps_other_servers(cfg: HeimdallConfig) -> None:
    path = cfg.root / "desk" / "claude_desktop_config.json"
    assert install_desktop(cfg, path).changed
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"]["andere"] = {"command": "x"}
    data["mcpServers"]["heimdall"]["env"] = {"A": "1"}
    data["theme"] = "dark"
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_bytes()
    assert not install_desktop(cfg, path).changed and path.read_bytes() == before

    data["mcpServers"]["heimdall"]["command"] = "veraltet"
    path.write_text(json.dumps(data), encoding="utf-8")
    res = install_desktop(cfg, path)
    after = json.loads(path.read_text(encoding="utf-8"))
    assert res.changed and res.backup is not None and res.backup.is_file()
    assert after["mcpServers"]["andere"] == {"command": "x"} and after["theme"] == "dark"
    assert after["mcpServers"]["heimdall"]["env"] == {"A": "1"}
    assert after["mcpServers"]["heimdall"]["command"] == sys.executable


@pytest.mark.parametrize("raw", ["{kaputt", "[]", '{"mcpServers": []}'])
def test_desktop_install_never_overwrites_broken_json(cfg: HeimdallConfig, raw: str) -> None:
    path = cfg.root / "claude_desktop_config.json"
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="nichts geändert"):
        install_desktop(cfg, path)
    assert path.read_text(encoding="utf-8") == raw
