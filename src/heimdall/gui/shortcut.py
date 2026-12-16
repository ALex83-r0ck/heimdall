"""Windows-Verknüpfungen auf dem Desktop und im Startmenü."""

import os
import subprocess
import sys
import sysconfig
from importlib.resources import files
from pathlib import Path

# Pfade kommen über Umgebungsvariablen: kein Quoting, kein Einschleusen von PowerShell-Code.
# GetFolderPath kennt auch einen nach OneDrive umgeleiteten Desktop.
SCRIPT = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$shell = New-Object -ComObject WScript.Shell
foreach ($folder in 'Desktop', 'Programs') {
    $path = Join-Path ([Environment]::GetFolderPath($folder)) 'Heimdall.lnk'
    $link = $shell.CreateShortcut($path)
    $link.TargetPath = $env:HEIMDALL_LINK_TARGET
    $link.Arguments = $env:HEIMDALL_LINK_ARGS
    $link.WorkingDirectory = $env:USERPROFILE
    $link.IconLocation = $env:HEIMDALL_LINK_ICON
    $link.Description = 'Heimdall Dashboard'
    $link.Save()
    $path
}
"""


def launch_command() -> list[str]:
    """Startbefehl der GUI ohne Konsolenfenster (Verknüpfung, Neustart nach Update)."""
    if sys.platform != "win32":
        return [sys.executable, "-m", "heimdall.gui"]
    # Der pythonw-Starter einer venv ruft je nach Python-Version python.exe auf und öffnet damit
    # ein Terminal. Deshalb direkt das Basis-Python, das die Pakete der venv einbindet.
    python = Path(sys.base_prefix) / "pythonw.exe"
    if not python.is_file():
        raise ValueError(f"{python} fehlt, Verknüpfung nicht möglich")
    packages = sysconfig.get_path("purelib")
    if "'" in packages:
        raise ValueError(f"Apostroph im Pfad wird nicht unterstützt: {packages}")
    code = (
        f"import site; site.addsitedir(r'{packages}'); "
        "from heimdall.gui.__main__ import main; raise SystemExit(main())"
    )
    return [str(python), "-I", "-c", code]


def create_shortcuts() -> list[str]:
    """Legt die Verknüpfungen an (vorhandene werden ersetzt) und liefert ihre Pfade."""
    if sys.platform != "win32":
        raise ValueError("Verknüpfungen gibt es nur unter Windows; sonst `heimdall gui` nutzen")
    python, _isolated, _c, code = launch_command()
    env = {
        **os.environ,
        "HEIMDALL_LINK_TARGET": python,
        "HEIMDALL_LINK_ARGS": f'-I -c "{code}"',
        "HEIMDALL_LINK_ICON": str(files("heimdall.gui").joinpath("heimdall.ico")),
    }
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"Verknüpfung fehlgeschlagen: {result.stderr.strip()[:400]}")
    return result.stdout.splitlines()
