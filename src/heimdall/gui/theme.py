"""Farben der GUI (ohne Qt-Import, damit Adapter und Tests sie nutzen können)."""

LEVEL = {"green": "#2FBF71", "yellow": "#E8A33D", "red": "#E5534B"}
NEUTRAL = "#8A94A3"
ACCENT = "#3D8BF2"  # Fallback, wenn Windows keine Akzentfarbe liefert
LEVEL_TEXT = {"green": "Im Rahmen", "yellow": "Haushalten", "red": "Am Limit"}
BUDGET_TEXT = {"green": "Budget im Rahmen", "yellow": "Budget knapp", "red": "Budget am Limit"}
