"""Versionsabgleich mit GitHub-Releases. Läuft nur auf ausdrücklichen Klick, nie automatisch."""

import json
import re
import urllib.request
from typing import Any

from heimdall.initconfig import Fetch

LATEST_URL = "https://api.github.com/repos/ALex83-r0ck/heimdall/releases/latest"


def _get(url: str, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": "heimdall-update-check"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read())
    if not isinstance(data, dict):
        raise ValueError("Antwort ist kein JSON-Objekt")
    return data


def _parts(version: str) -> tuple[int, ...]:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version.strip())
    if not match:
        raise ValueError(f"unbekanntes Versionsformat {version!r}")
    return tuple(int(x) for x in match.groups())


def update_status(current: str, fetch: Fetch | None = None) -> str:
    try:
        latest = str((fetch or _get)(LATEST_URL, 5.0).get("tag_name"))
        newer = _parts(latest) > _parts(current)
    except (OSError, ValueError) as exc:
        return f"Version {current} (Update-Prüfung nicht möglich: {type(exc).__name__})"
    return f"Version {current} – " + (f"Update {latest} verfügbar" if newer else "aktuell")
