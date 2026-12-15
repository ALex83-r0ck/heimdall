"""Strukturierte Generierung über lokale Ollama-Modelle (Coder- und Review-Rolle)."""

import http.client
import json
import time
import urllib.error
from typing import NamedTuple

from pydantic import BaseModel, ValidationError

from heimdall.config import OllamaConfig
from heimdall.smart import OllamaUnavailable, Transport, http_post_json

CHARS_PER_TOKEN = 3  # Code ist tokenreicher als Prosa; lieber zu früh abbrechen


class InvalidAnswer(ValueError):
    """Modell hat geantwortet, aber abgeschnitten oder nicht schemakonform."""


class Usage(NamedTuple):
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0

    def plus(self, other: "Usage") -> "Usage":
        return Usage(*(a + b for a, b in zip(self, other, strict=True)))


def prompt_budget_chars(cfg: OllamaConfig, max_tokens: int) -> int:
    """Platz für System + Prompt; darüber würde Ollama den Anfang still abschneiden."""
    return (cfg.num_ctx - max_tokens) * CHARS_PER_TOKEN


def _detail(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        try:
            return f"HTTP {exc.code}: {json.loads(exc.read())['error']}"
        except (OSError, ValueError, KeyError, TypeError):
            return f"HTTP {exc.code}"
    return f"{type(exc).__name__}: {exc}"


def generate[T: BaseModel](
    cfg: OllamaConfig,
    model: str,
    system: str,
    prompt: str,
    schema: type[T],
    max_tokens: int,
    transport: Transport = http_post_json,
) -> tuple[T, Usage]:
    size, room = len(system) + len(prompt), prompt_budget_chars(cfg, max_tokens)
    if size > room:
        raise ValueError(
            f"Eingabe zu groß für {model} ({size} > {room} Zeichen):"
            " weniger Dateien übergeben oder ollama.num_ctx erhöhen"
        )
    payload = {
        "model": model,
        "system": system,
        "prompt": prompt,
        "stream": False,
        "format": schema.model_json_schema(),
        "keep_alive": "10m",
        "options": {"temperature": 0, "num_predict": max_tokens, "num_ctx": cfg.num_ctx},
    }
    url = cfg.endpoint.rstrip("/") + "/api/generate"
    start = time.perf_counter()
    try:
        data = transport(url, payload, cfg.generate_timeout_s)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise OllamaUnavailable(f"Ollama: {_detail(exc)[:200]}") from exc
    usage = Usage(
        int(data.get("prompt_eval_count") or 0),
        int(data.get("eval_count") or 0),
        int((time.perf_counter() - start) * 1000),
    )
    if data.get("done_reason") == "length":
        raise InvalidAnswer(f"Antwort nach {max_tokens} Tokens abgeschnitten")
    try:
        return schema.model_validate_json(str(data.get("response", ""))), usage
    except ValidationError as exc:
        detail = exc.errors()[0]["msg"]
        raise InvalidAnswer(f"Antwort entspricht nicht dem Schema: {detail}") from exc
