"""Start per Verknüpfung oder `python -m heimdall.gui`: ohne Konsole, Fehler als Meldungsfenster."""

import sys

from heimdall import gui


def _show_error(message: str) -> None:
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, "Heimdall", 0x10)
    elif sys.stderr is not None:
        print(message, file=sys.stderr)


def main() -> int:
    try:
        gui.launch()
    except Exception as exc:  # ohne Konsole bliebe jeder Startfehler sonst unsichtbar
        _show_error(f"Das Dashboard konnte nicht starten.\n\n{exc or type(exc).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
