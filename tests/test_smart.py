import json
import socket
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest
from pydantic import ValidationError

from heimdall.config import OllamaConfig, TrimConfig, load_config
from heimdall.hooks import HookInput, post_tool_use
from heimdall.loopguard import LoopGuard
from heimdall.models import LogDigest, normalize_signature
from heimdall.smart import Compressor, OllamaSummarizer, smart_trim

DIGEST = {
    "root_cause": "Division by zero in compute_ratio when total is 0.",
    "location": "src/app/metrics.py:42",
    "suggested_fix": "Guard against total == 0 before dividing.",
    "normalized_signature": "ZeroDivisionError: division by zero",
}


def pytest_traceback(n: int = 200, addr: str = "0x7f3a9c", line: int = 42) -> str:
    head = ["============================= test session starts ============================="]
    frames: list[str] = []
    while len(head) + len(frames) < n - 6:
        frames += [
            f'  File "/tmp/pytest-of-u/pytest-{line}/lib/mod.py", line {line}, in fn',
            f"    value = helper(obj_at_{addr}, total)",
        ]
    tail = [
        "Traceback (most recent call last):",
        f'  File "src/app/metrics.py", line {line}, in compute_ratio',
        "    return part / total",
        "E   ZeroDivisionError: division by zero",
        "FAILED tests/test_metrics.py::test_ratio - ZeroDivisionError: division by zero",
        "========================= 1 failed in 0.42s =========================",
    ]
    return "\n".join(head + frames + tail)


class FakeTransport:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[tuple[str, dict[str, Any], float]] = []

    def __call__(self, url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        self.calls.append((url, payload, timeout))
        if isinstance(self.response, Exception):
            raise self.response
        return {"response": self.response}


def _smart(transport: FakeTransport, text: str, cfg: OllamaConfig | None = None) -> Any:
    cfg = cfg or OllamaConfig()
    return smart_trim(text, TrimConfig(), cfg, OllamaSummarizer(cfg, transport))


# --- Konfiguration & Lokalität ---------------------------------------------


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://example.com:11434",
        "https://api.openai.com",
        "http://10.0.0.5:11434",
        "http://localhost.evil.com:11434",
        "ftp://127.0.0.1:11434",
        "http://127.0.0.1:11434/proxy?to=x",
        "http://user@127.0.0.1:11434",
    ],
)
def test_external_endpoints_rejected(endpoint: str) -> None:
    with pytest.raises(ValidationError):
        OllamaConfig(endpoint=endpoint)


@pytest.mark.parametrize(
    "endpoint", ["http://127.0.0.1:11434", "http://localhost:9", "http://[::1]:11434/"]
)
def test_local_endpoints_accepted(endpoint: str) -> None:
    assert OllamaConfig(endpoint=endpoint).endpoint == endpoint


def test_local_config_toml_overrides_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.heimdall.ollama]\nmodel = "gemma3:4b"\ntimeout_s = 5.0\n'
    )
    (tmp_path / ".heimdall").mkdir()
    (tmp_path / ".heimdall" / "config.toml").write_text("[ollama]\ntimeout_s = 3.0\n")
    cfg = load_config(tmp_path).ollama
    assert (cfg.model, cfg.timeout_s) == ("gemma3:4b", 3.0)


def test_external_endpoint_in_config_file_rejected(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.heimdall.ollama]\nendpoint = "http://example.com:11434"\n'
    )
    with pytest.raises(ValueError, match="lokal"):
        load_config(tmp_path)


# --- Online-Pfad (Mock) ----------------------------------------------------


def test_200_line_traceback_condensed_to_validated_digest() -> None:
    raw = pytest_traceback(200)
    transport = FakeTransport(json.dumps(DIGEST))
    res = _smart(transport, raw)
    assert res.source == "ollama"
    assert isinstance(res.digest, LogDigest)
    assert res.digest.location == "src/app/metrics.py:42"
    assert res.out_chars < res.raw_chars / 5
    assert "ZeroDivisionError: division by zero" in res.text  # Originalzeile als Anker
    url, payload, timeout = transport.calls[0]
    assert url == "http://127.0.0.1:11434/api/generate"
    assert payload["format"] == LogDigest.model_json_schema()
    assert payload["options"]["num_predict"] == 150 and payload["stream"] is False
    assert len(payload["prompt"].splitlines()) <= OllamaConfig().input_max_lines
    assert timeout == OllamaConfig().timeout_s


def test_overlong_fields_are_capped() -> None:
    digest = LogDigest.model_validate({**DIGEST, "root_cause": "x" * 5000})
    assert len(digest.root_cause) == 240


def test_short_log_stays_deterministic_without_model_call() -> None:
    transport = FakeTransport(json.dumps(DIGEST))
    res = _smart(transport, "E   ValueError: kurz")
    assert res.source == "deterministic" and transport.calls == []


def test_long_log_without_errors_stays_deterministic() -> None:
    transport = FakeTransport(json.dumps(DIGEST))
    res = _smart(transport, "\n".join(f"ok {i}" for i in range(300)))
    assert res.source == "deterministic" and transport.calls == []


# --- Fallbacks -------------------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        "das ist kein json",
        '{"root_cause": "x"}',  # Pflichtfeld fehlt
        '{"root_cause": "", "normalized_signature": "E"}',  # leere Ursache
        TimeoutError("timed out"),
        ConnectionRefusedError("refused"),
    ],
)
def test_invalid_or_failing_ollama_falls_back(response: Any) -> None:
    raw = pytest_traceback(200)
    res = _smart(FakeTransport(response), raw)
    assert res.source == "fallback" and res.digest is None and res.fallback_reason
    assert len(res.text.splitlines()) <= TrimConfig().max_lines
    assert "E   ZeroDivisionError: division by zero" in res.text


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_real_offline_endpoint_falls_back_fast() -> None:
    # Windows meldet "refused" erst nach ~2 s Retries; entscheidend: kein Hänger, Exit sauber.
    cfg = OllamaConfig(endpoint=f"http://127.0.0.1:{_free_port()}", timeout_s=4.0)
    start = time.perf_counter()
    res = smart_trim(pytest_traceback(), TrimConfig(), cfg, OllamaSummarizer(cfg))
    assert res.source == "fallback"
    assert time.perf_counter() - start < 4.5


@pytest.fixture
def hanging_server() -> Iterator[int]:
    """Nimmt Verbindungen an (Backlog), antwortet aber nie."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    yield int(srv.getsockname()[1])
    srv.close()


def test_real_timeout_falls_back_without_hanging(hanging_server: int) -> None:
    cfg = OllamaConfig(endpoint=f"http://127.0.0.1:{hanging_server}", timeout_s=0.3)
    start = time.perf_counter()
    res = smart_trim(pytest_traceback(), TrimConfig(), cfg, OllamaSummarizer(cfg))
    assert res.source == "fallback" and "timed out" in (res.fallback_reason or "")
    assert time.perf_counter() - start < 2.0


def test_proxy_env_is_ignored(monkeypatch: pytest.MonkeyPatch, hanging_server: int) -> None:
    # Ein Proxy würde Logs nach außen leiten; der Client muss ihn ignorieren.
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{hanging_server}")
    # Über den (hängenden) Proxy gäbe es einen Timeout; direkt gibt es "refused".
    cfg = OllamaConfig(endpoint=f"http://127.0.0.1:{_free_port()}", timeout_s=6.0)
    res = smart_trim(pytest_traceback(), TrimConfig(), cfg, OllamaSummarizer(cfg))
    assert res.source == "fallback"
    assert "timed out" not in (res.fallback_reason or "")  # Proxy wurde nicht benutzt


def test_disabled_ollama_never_calls_model() -> None:
    transport = FakeTransport(json.dumps(DIGEST))
    res = _smart(transport, pytest_traceback(), OllamaConfig(enabled=False))
    assert res.source == "deterministic" and transport.calls == []


# --- Semantische Signatur & LoopGuard ---------------------------------------


def test_normalize_signature_removes_variable_parts() -> None:
    a = normalize_signature("KeyError at 0x7f00aa in /tmp/pytest-3/x.py line 12")
    b = normalize_signature("KeyError at 0x1234ff in /tmp/pytest-9/x.py line 99")
    assert a == b


def test_different_tracebacks_same_signature_block(con: duckdb.DuckDBPyConnection) -> None:
    sigs = iter(
        [
            "ZeroDivisionError: division by zero (line 42)",
            "ZeroDivisionError: division by zero (line 97)",
        ]
    )

    class Rotating(FakeTransport):
        def __call__(self, url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            return {"response": json.dumps({**DIGEST, "normalized_signature": next(sigs)})}

    cfg = OllamaConfig()
    compress = Compressor(TrimConfig(), cfg, OllamaSummarizer(cfg, Rotating(None)))
    guard = LoopGuard(con, 2)

    def failure(tb: str) -> HookInput:
        return HookInput(
            hook_event_name="PostToolUseFailure",
            session_id="s",
            tool_name="Bash",
            tool_input={"command": "pytest"},
            error="Exit code 1\n" + tb,
        )

    tb1, tb2 = pytest_traceback(addr="0xaaa", line=42), pytest_traceback(addr="0xbbb", line=97)
    assert tb1 != tb2
    first = json.loads(post_tool_use(failure(tb1), guard, compress).stdout)
    assert "Ursache:" in first["hookSpecificOutput"]["additionalContext"]
    second = json.loads(post_tool_use(failure(tb2), guard, compress).stdout)
    assert second["continue"] is False
    assert [r.source for r in compress.results] == ["ollama", "ollama"]


def test_circuit_breaker_skips_ollama_after_failure(tmp_path: Path) -> None:
    circuit = tmp_path / "ollama.offline"
    failing = FakeTransport(ConnectionRefusedError("refused"))
    cfg = OllamaConfig()
    summarizer = OllamaSummarizer(cfg, failing, circuit_file=circuit)
    smart_trim(pytest_traceback(), TrimConfig(), cfg, summarizer)
    res = smart_trim(pytest_traceback(), TrimConfig(), cfg, summarizer)
    assert len(failing.calls) == 1 and "circuit" in (res.fallback_reason or "")
    # Nach Ablauf des Cooldowns wird wieder versucht.
    ok = FakeTransport(json.dumps(DIGEST))
    cool = OllamaConfig(offline_cooldown_s=0)
    res = smart_trim(pytest_traceback(), TrimConfig(), cool, OllamaSummarizer(cool, ok, circuit))
    assert res.source == "ollama"


def test_invalid_answer_does_not_trip_circuit(tmp_path: Path) -> None:
    circuit = tmp_path / "ollama.offline"
    cfg = OllamaConfig()
    summarizer = OllamaSummarizer(cfg, FakeTransport("kein json"), circuit_file=circuit)
    smart_trim(pytest_traceback(), TrimConfig(), cfg, summarizer)
    assert not circuit.exists()
