"""Phase 9: Einstellungen aus der GUI – gezielt, kommentarerhaltend, nie ungültig."""

from pathlib import Path

import pytest

from heimdall import settings
from heimdall.config import global_dir, load_config
from heimdall.settings import BY_KEY, parse_value, save, set_value
from tests.fakes import make_project


def test_set_value_keeps_comments_and_activates_table() -> None:
    text = "# Kopf\n# [budget]\n# Kommentar\n# limit_5h =\n\n[gate]\nx = 1\n"
    out = set_value(text, "budget", "limit_5h", 4_000_000)
    assert out == "# Kopf\n[budget]\n# Kommentar\nlimit_5h = 4000000\n\n[gate]\nx = 1\n"
    assert set_value(out, "budget", "limit_5h", None).count("# limit_5h = 4000000") == 1


def test_set_value_prefers_active_table() -> None:
    text = "# [budget]\n# limit_5h =\n\n[budget]\nwarn_pct = 0.5\n"
    out = set_value(text, "budget", "limit_5h", 7)
    assert out.endswith("[budget]\nlimit_5h = 7\nwarn_pct = 0.5\n") and out.startswith("# [budget]")


def test_set_value_top_level_and_missing_table() -> None:
    out = set_value("[gate]\nx = 1\n", "", "loop_threshold", 3)
    assert out.startswith("loop_threshold = 3\n[gate]")
    assert set_value("a = 1", "cache", "ttl_s", 60) == "a = 1\n\n[cache]\nttl_s = 60\n"
    assert set_value("a = 1\n", "cache", "ttl_s", None) == "a = 1\n"


@pytest.mark.parametrize(
    ("key", "raw", "value"),
    [
        ("budget.limit_5h", "4M", 4_000_000),
        ("budget.limit_5h", "", None),
        ("budget.warn_pct", "75%", 0.75),
        ("budget.warn_pct", "0,8", 0.8),
        ("budget.weekly_reset_weekday", "Donnerstag", 3),
        ("budget.weekly_reset_weekday", "6", 6),
        ("ollama.coder_model", " qwen2.5-coder:7b ", "qwen2.5-coder:7b"),
    ],
)
def test_parse_value(key: str, raw: str, value: object) -> None:
    assert parse_value(BY_KEY[key], raw) == value


@pytest.mark.parametrize(("key", "raw"), [("budget.limit_5h", "50%"), ("budget.agents_red", "x")])
def test_parse_value_rejects(key: str, raw: str) -> None:
    with pytest.raises(ValueError, match="ungültig"):
        parse_value(BY_KEY[key], raw)


def test_global_save_creates_commented_file_and_reports_source(tmp_path: Path) -> None:
    folder = tmp_path / "frei"
    folder.mkdir()
    res = save(folder, "global", {"budget.limit_5h": 4_000_000, "budget.weekly_reset_hour": 16})
    assert res.path == global_dir() / "config.toml" and res.backup is None
    assert "# Heimdall – globale Konfiguration" in res.path.read_text(encoding="utf-8")
    assert load_config(folder).budget.limit_5h == 4_000_000
    assert list(folder.iterdir()) == []  # nichts im Projektordner
    values = {v.setting.key: v for v in settings.current(folder)}
    assert (values["budget.limit_5h"].text, values["budget.limit_5h"].source) == ("4.00M", "global")
    assert values["ollama.fast_model"].source == "Standard" and values["ollama.fast_model"].value
    assert save(folder, "global", {"budget.limit_5h": 4_000_000}).text == "Keine Änderung"
    assert save(folder, "global", {"budget.limit_5h": None}).backup is not None
    assert load_config(folder).budget.limit_5h is None


def test_invalid_combination_is_rolled_back(tmp_path: Path) -> None:
    folder = tmp_path / "frei"
    folder.mkdir()
    save(None, "global", {"budget.warn_pct": 0.5})
    before = (global_dir() / "config.toml").read_bytes()
    with pytest.raises(ValueError, match="Nicht gespeichert"):
        save(folder, "global", {"budget.warn_pct": 0.95})  # >= critical_pct
    assert (global_dir() / "config.toml").read_bytes() == before


def test_project_scope_and_override_warning(tmp_path: Path) -> None:
    cfg = make_project(tmp_path, "budget = { limit_5h = 1000 }\n")
    res = save(cfg.root, "global", {"budget.limit_5h": 5000})
    assert res.overridden == ["Limit 5-Stunden-Fenster"] and "überschrieben" in res.text
    res = save(cfg.root, "project", {"gate.min_changed_lines": 3, "budget.limit_5h": 2000})
    assert res.path == cfg.root / ".heimdall" / "config.toml" and not res.overridden
    cfg = load_config(cfg.root)
    assert (cfg.gate.min_changed_lines, cfg.budget.limit_5h) == (3, 2000)
    with pytest.raises(ValueError, match="nur je Projekt"):
        save(cfg.root, "global", {"gate.min_changed_lines": 3})


def test_project_scope_needs_setup(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="einrichten"):
        save(tmp_path, "project", {"loop_threshold": 3})
