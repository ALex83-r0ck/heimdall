"""Lokale Ollama-Vorauswertung mit hartem Fallback auf den deterministischen Trimmer."""

import http.client
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from heimdall.config import OllamaConfig, TrimConfig
from heimdall.models import LogDigest, SmartResult
from heimdall.trim import ERROR_RE, trim

WARNING_MARKERS = ("warning", "Warning", "WARN")

SYSTEM_PROMPT = (
    "You compress build/test/tool logs for a coding agent. Reply ONLY with JSON matching the "
    "schema. root_cause: the underlying error in one sentence. location: file:line of the "
    "failing code (not library internals), or empty. suggested_fix: one concrete fix, or empty. "
    "normalized_signature: '<ExceptionType>: <core message>' with all variable parts removed "
    "(numbers, memory addresses, temp paths, line numbers, timestamps). Be terse."
)

# (url, payload, timeout_s) -> JSON-Antwort; austauschbar für Tests.
Transport = Callable[[str, dict[str, Any], float], dict[str, Any]]


class OllamaUnavailable(Exception):
    """Ollama offline, zu langsam oder Antwort unbrauchbar → deterministischer Fallback."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        raise urllib.error.URLError("Redirects sind gesperrt (nur lokal)")


# Ohne Proxy (HTTP_PROXY würde sonst greifen) und ohne Redirects: Daten bleiben lokal.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def http_get_json(url: str, timeout: float) -> dict[str, Any]:
    with _OPENER.open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
        data = json.loads(resp.read())
    if not isinstance(data, dict):
        raise ValueError("Antwort ist kein JSON-Objekt")
    return data


def http_post_json(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    if not isinstance(data, dict):
        raise ValueError("Antwort ist kein JSON-Objekt")
    return data


def http_post_lines(
    url: str, payload: dict[str, Any], timeout: float, on_line: Callable[[dict[str, Any]], None]
) -> None:
    """POST mit NDJSON-Antwort (z. B. /api/pull); ruft `on_line` je Zeile auf."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        for line in resp:
            if line.strip():
                on_line(json.loads(line))


def circuit_open(circuit: Path | None, cooldown_s: float) -> bool:
    """Nach Verbindungsfehlern Ollama kurz überspringen (Windows braucht ~2 s pro Refuse)."""
    if circuit is None or not circuit.exists():
        return False
    return time.time() - circuit.stat().st_mtime < cooldown_s


def trip_circuit(circuit: Path | None) -> None:
    if circuit is None:
        return
    try:
        circuit.parent.mkdir(parents=True, exist_ok=True)
        circuit.touch()
    except OSError:
        pass  # Schalter ist Optimierung; Fallback darf daran nie scheitern


class OllamaSummarizer:
    def __init__(
        self,
        cfg: OllamaConfig,
        transport: Transport = http_post_json,
        circuit_file: Path | None = None,
    ) -> None:
        self._cfg = cfg
        self._transport = transport
        self._circuit = circuit_file

    def summarize(self, log: str) -> LogDigest:
        cfg = self._cfg
        if circuit_open(self._circuit, cfg.offline_cooldown_s):
            raise OllamaUnavailable("circuit open (Ollama kürzlich nicht erreichbar)")
        payload = {
            "model": cfg.fast,
            "system": SYSTEM_PROMPT,
            "prompt": log,
            "stream": False,
            "format": LogDigest.model_json_schema(),
            "keep_alive": "10m",
            "options": {"temperature": 0, "num_predict": cfg.max_tokens},
        }
        url = cfg.endpoint.rstrip("/") + "/api/generate"
        try:
            response = self._transport(url, payload, cfg.timeout_s)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            # Transportfehler (offline, Timeout, Modell fehlt): Schalter auslösen.
            trip_circuit(self._circuit)
            raise OllamaUnavailable(f"{type(exc).__name__}: {str(exc)[:120]}") from exc
        try:
            return LogDigest.model_validate_json(str(response.get("response", "")))
        except (ValueError, ValidationError) as exc:
            # ValidationError/JSONDecodeError sind ValueErrors: ungültige Modellantwort.
            raise OllamaUnavailable(f"{type(exc).__name__}: {str(exc)[:120]}") from exc


def is_eligible(text: str, min_lines: int) -> bool:
    """Nur lange Logs mit Fehlern/Warnungen gehen ans Modell; der Rest bleibt deterministisch."""
    lines = text.splitlines()
    if len(lines) <= min_lines:
        return False
    return any(ERROR_RE.search(line) or any(m in line for m in WARNING_MARKERS) for line in lines)


def render_digest(digest: LogDigest, text: str, max_error_lines: int = 5) -> str:
    errors = [line.strip() for line in text.splitlines() if ERROR_RE.search(line)]
    lines = [f"[heimdall:ollama] Ursache: {digest.root_cause}"]
    if digest.location:
        lines.append(f"Ort: {digest.location}")
    if digest.suggested_fix:
        lines.append(f"Fix: {digest.suggested_fix}")
    lines.append(f"Signatur: {digest.normalized_signature}")
    if errors:
        # Originale Fehlerzeilen als Anker gegen Halluzinationen.
        lines += ["--- Fehlerzeilen (Original) ---", *errors[-max_error_lines:]]
    return "\n".join(lines)


def smart_trim(
    text: str,
    trim_cfg: TrimConfig,
    ollama_cfg: OllamaConfig,
    summarizer: OllamaSummarizer | None = None,
) -> SmartResult:
    det = trim(text, trim_cfg).text
    raw = len(text)
    if not (ollama_cfg.enabled and summarizer and is_eligible(text, ollama_cfg.min_lines)):
        return SmartResult(text=det, source="deterministic", out_chars=len(det), raw_chars=raw)

    # Modell sieht eine vorgekürzte Fassung: hält Latenz und Kontext klein.
    model_input = trim(
        text, trim_cfg.model_copy(update={"max_lines": ollama_cfg.input_max_lines})
    ).text
    start = time.perf_counter()
    try:
        digest = summarizer.summarize(model_input)
    except OllamaUnavailable as exc:
        return SmartResult(
            text=det,
            source="fallback",
            out_chars=len(det),
            latency_ms=int((time.perf_counter() - start) * 1000),
            fallback_reason=str(exc),
            raw_chars=raw,
        )
    out = render_digest(digest, text)
    if len(out) >= len(det):  # Verdichtung lohnt nicht → deterministisch bleiben
        return SmartResult(
            text=det,
            source="fallback",
            out_chars=len(det),
            fallback_reason="digest not shorter",
            raw_chars=raw,
        )
    return SmartResult(
        text=out,
        source="ollama",
        out_chars=len(out),
        digest=digest,
        latency_ms=int((time.perf_counter() - start) * 1000),
        raw_chars=raw,
    )


class Compressor:
    """Sammelt Ergebnisse, damit Telemetrie später ohne offene DB geschrieben werden kann."""

    def __init__(
        self,
        trim_cfg: TrimConfig,
        ollama_cfg: OllamaConfig,
        summarizer: OllamaSummarizer | None = None,
    ) -> None:
        self._trim = trim_cfg
        self._ollama = ollama_cfg
        self._summarizer = summarizer
        self.results: list[SmartResult] = []

    @classmethod
    def deterministic(cls, trim_cfg: TrimConfig | None = None) -> "Compressor":
        return cls(trim_cfg or TrimConfig(), OllamaConfig(enabled=False))

    @classmethod
    def from_config(
        cls, trim_cfg: TrimConfig, ollama_cfg: OllamaConfig, circuit_file: Path | None = None
    ) -> "Compressor":
        summarizer = (
            OllamaSummarizer(ollama_cfg, circuit_file=circuit_file) if ollama_cfg.enabled else None
        )
        return cls(trim_cfg, ollama_cfg, summarizer)

    @property
    def trim_cfg(self) -> TrimConfig:
        return self._trim

    def wants(self, text: str) -> bool:
        """Lohnt sich eine Bearbeitung? Kurze, saubere Ausgaben bleiben unangetastet."""
        return trim(text, self._trim).trimmed or (
            self._ollama.enabled and is_eligible(text, self._ollama.min_lines)
        )

    def __call__(self, text: str) -> SmartResult:
        result = smart_trim(text, self._trim, self._ollama, self._summarizer)
        self.results.append(result)
        return result
