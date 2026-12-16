"""Updates aus der GUI: erkennen, wie Heimdall installiert ist, prüfen und aktualisieren.

Ein laufendes Python hält unter Windows seine DLLs (Qt, DuckDB) gesperrt. Deshalb aktualisiert
ein kleiner Helfer *nach* dem Beenden der GUI: er wartet auf ihr Ende, führt die Befehle aus,
schreibt das Ergebnis nach `~/.heimdall/update-result.json` und startet die GUI neu.
Der Helfer importiert nichts aus Heimdall und läuft mit dem Basis-Python (`-I`).
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from heimdall import __version__
from heimdall.config import global_dir

REPO = "https://github.com/ALex83-r0ck/heimdall"
MAIN_PYPROJECT = "https://raw.githubusercontent.com/ALex83-r0ck/heimdall/main/pyproject.toml"
TOOL_SPEC = f"heimdall[gui] @ git+{REPO}"
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: keine aufblitzenden Konsolen unter Windows
NEW_GROUP = 0x00000200  # CREATE_NEW_PROCESS_GROUP: Helfer überlebt das Ende der GUI

Kind = Literal["checkout", "tool", "unknown"]
Run = Callable[[list[str], Path | None], tuple[int, str]]
FetchText = Callable[[str], str]


@dataclass(frozen=True)
class Install:
    kind: Kind
    path: Path  # Repo-Ordner (checkout) bzw. Umgebung (tool)


@dataclass(frozen=True)
class UpdateInfo:
    install: Install
    current: str
    latest: str | None
    behind: int  # neue Commits (nur checkout)
    available: bool
    text: str


def detect(module_dir: Path | None = None, prefix: Path | None = None) -> Install:
    """Git-Checkout (`uv sync` im Repo), uv-Tool oder unbekannt (z. B. pip)."""
    module_dir = module_dir or Path(__file__).resolve().parent
    prefix = prefix or Path(sys.prefix)
    repo = module_dir.parent.parent  # <repo>/src/heimdall
    if module_dir.parent.name == "src" and (repo / ".git").exists():
        return Install("checkout", repo)
    if (prefix / "uv-receipt.toml").is_file():
        return Install("tool", prefix)
    return Install("unknown", prefix)


def _run(cmd: list[str], cwd: Path | None) -> tuple[int, str]:
    flags = NO_WINDOW if sys.platform == "win32" else 0
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120, check=False, creationflags=flags,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def _fetch_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "heimdall-update-check"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return str(response.read().decode("utf-8"))


def _version(pyproject: str) -> str:
    version = tomllib.loads(pyproject).get("project", {}).get("version")
    if not isinstance(version, str):
        raise ValueError("keine Version in pyproject.toml")
    return version


def parts(version: str) -> tuple[int, ...]:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version.strip())
    if not match:
        raise ValueError(f"unbekanntes Versionsformat {version!r}")
    return tuple(int(x) for x in match.groups())


def check(
    install: Install | None = None,
    *,
    run: Run = _run,
    fetch: FetchText = _fetch_text,
    current: str = __version__,
) -> UpdateInfo:
    """Fragt nur GitHub (bzw. `git fetch`) – es verlassen keine Projektdaten die Maschine."""
    install = install or detect()
    try:
        if install.kind == "checkout":
            code, out = run(["git", "fetch", "--quiet"], install.path)
            if code:
                raise OSError(f"git fetch: {out[-300:]}")
            code, out = run(["git", "rev-list", "--count", "HEAD..@{u}"], install.path)
            if code:
                raise OSError(f"kein Upstream-Branch: {out[-300:]}")
            behind = int(out.split()[-1])
            code, out = run(["git", "show", "@{u}:pyproject.toml"], install.path)
            latest = _version(out) if code == 0 else None
            available = behind > 0
            text = (f"{behind} neue Commits" + (f" (Version {latest})" if latest else "")
                    if available else "aktuell")  # fmt: skip
        else:
            latest = _version(fetch(MAIN_PYPROJECT))
            behind = 0
            available = parts(latest) > parts(current)
            text = f"Version {latest} verfügbar" if available else "aktuell"
    except (OSError, ValueError) as exc:
        text = f"Prüfung nicht möglich: {exc}"
        return UpdateInfo(install, current, None, 0, False, text)
    if available and install.kind == "unknown":
        text += " – Installation unbekannt, bitte von Hand aktualisieren"
        available = False
    return UpdateInfo(install, current, latest, behind, available, f"Heimdall {current}: {text}")


def commands(install: Install) -> list[list[str]]:
    uv = shutil.which("uv")
    if uv is None:
        raise ValueError("uv nicht gefunden (PATH) – Update nur mit uv möglich")
    if install.kind == "checkout":
        git = shutil.which("git")
        if git is None:
            raise ValueError("git nicht gefunden (PATH)")
        return [[git, "pull", "--ff-only"], [uv, "sync", "--extra", "gui"]]
    if install.kind == "tool":
        return [[uv, "tool", "install", "--force", "--reinstall-package", "heimdall", TOOL_SPEC]]
    raise ValueError("Installation unbekannt – bitte von Hand aktualisieren")


def result_file() -> Path:
    return global_dir() / "update-result.json"


def take_result() -> dict[str, object] | None:
    """Ergebnis des letzten Updates, genau einmal (danach gelöscht)."""
    path = result_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        path.unlink()
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


HELPER = r"""
import json, os, subprocess, sys, time
job = json.loads(open(sys.argv[1], encoding="utf-8").read())
win = sys.platform == "win32"

def alive(pid):
    if win:
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == 0x102  # TIMEOUT
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True

end = time.time() + 60
while alive(job["pid"]) and time.time() < end:
    time.sleep(0.3)
log, ok = [], True
env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
for cmd in job["commands"]:
    try:
        proc = subprocess.run(cmd, cwd=job["cwd"], env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=900,
                              creationflags=0x08000000 if win else 0)
        out, code = (proc.stdout + proc.stderr).strip(), proc.returncode
    except Exception as exc:
        out, code = f"{type(exc).__name__}: {exc}", 1
    log.append("$ " + " ".join(cmd) + "\n" + out[-1500:])
    if code:
        ok = False
        break
os.makedirs(os.path.dirname(job["result"]), exist_ok=True)
with open(job["result"] + ".tmp", "w", encoding="utf-8") as fh:
    json.dump({"ok": ok, "from": job["version"], "log": "\n\n".join(log)}, fh)
os.replace(job["result"] + ".tmp", job["result"])
if job["relaunch"]:
    subprocess.Popen(job["relaunch"], cwd=os.path.expanduser("~"), close_fds=True,
                     creationflags=0x00000200 if win else 0)
"""


def start(install: Install, relaunch: list[str], *, pid: int | None = None) -> Path:
    """Startet den Helfer losgelöst; die GUI muss sich danach selbst beenden."""
    job = {
        "pid": pid or os.getpid(),
        "commands": commands(install),
        "cwd": str(install.path if install.kind == "checkout" else Path.home()),
        "result": str(result_file()),
        "version": __version__,
        "relaunch": relaunch,
    }
    folder = Path(tempfile.mkdtemp(prefix="heimdall-update-"))
    (folder / "helper.py").write_text(HELPER, encoding="utf-8")
    (folder / "job.json").write_text(json.dumps(job), encoding="utf-8")
    python = Path(sys.base_prefix) / ("pythonw.exe" if sys.platform == "win32" else "bin/python3")
    if not python.is_file():
        python = Path(sys.executable)
    flags = (NO_WINDOW | NEW_GROUP) if sys.platform == "win32" else 0
    subprocess.Popen(
        [str(python), "-I", str(folder / "helper.py"), str(folder / "job.json")],
        cwd=folder, close_fds=True, creationflags=flags,
        start_new_session=sys.platform != "win32",
    )  # fmt: skip
    return folder
