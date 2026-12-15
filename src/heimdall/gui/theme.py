"""Farben und Schrift der GUI (ohne Kivy-Import)."""

import os
from pathlib import Path


def rgba(hex_color: str, alpha: float = 1.0) -> list[float]:
    return [*(int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5)), alpha]


BG = rgba("#0C1016")
CARD = rgba("#151B24")
RAISED = rgba("#212A36")
RAISED_HOVER = rgba("#2D3847")
EDGE = rgba("#263040")
TEXT = rgba("#EEF2F7")
DIM = rgba("#9BA8B8")
ACCENT = rgba("#7DB7F5")
ACCENT_HOVER = rgba("#A3CDF9")
ON_ACCENT = rgba("#0B1A2B")
BAR = rgba("#41618A")
RAIL = rgba("#10151C")
DANGER = rgba("#4A2A2C")
DANGER_HOVER = rgba("#5E3437")
CLEAR = [0.0, 0.0, 0.0, 0.0]
LEVEL = {"green": rgba("#35C27B"), "yellow": rgba("#F2B33D"), "red": rgba("#F0645A")}

FONT = "Roboto"  # liegt Kivy bei; `app.py` nimmt unter Windows Segoe UI


def system_font() -> tuple[str, str] | None:
    """(normal, halbfett) der Windows-Systemschrift."""
    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    regular, semibold = fonts / "segoeui.ttf", fonts / "seguisb.ttf"
    return (str(regular), str(semibold)) if regular.is_file() and semibold.is_file() else None
