import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

from heimdall import doctor
from heimdall.cli import main
from heimdall.config import HeimdallConfig, OllamaConfig, load_config
from heimdall.doctor import Level
from heimdall.initconfig import (
    Fetch,
    LocalModel,
    check_model,
    init_config,
    render_config,
    suitable,
)

DEFAULT = OllamaConfig().model


def _tags(*models: tuple[str, str, str]) -> Fetch:
    """(name, family, parameter_size)"""

    def fetch(url: str, timeout: float) -> dict[str, Any]:
        return {
            "models": [
                {"name": n, "details": {"family": f, "parameter_size": p}} for n, f, p in models
            ]
        }

    return fetch


QWEN = ("qwen2.5:3b", "qwen2", "3.1B")
EMBED = ("nomic-embed-text:latest", "nomic-bert", "137M")
BIG = ("llama3.3:70b", "llama", "70.6B")


def _offline(url: str, timeout: float) -> dict[str, Any]:
    raise ConnectionRefusedError


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname = 'x'\n\n[tool.heimdall.budget]\nlimit_5h = 500000\n"
        "[tool.heimdall.gate]\nmin_changed_lines = 3\n",
        encoding="utf-8",
    )
    return tmp_path


def _uncomment(text: str) -> str:
    out = []
    for line in text.splitlines():
        body = line[2:] if line.startswith("# ") else line
        if re.fullmatch(r"\[[\w.]+\]", body) or re.match(r"[\w-]+ = \S", body):
            out.append(body)
    return "\n".join(out)


def test_rendered_defaults_roundtrip_to_model_defaults() -> None:
    text = render_config()
    assert tomllib.loads(text) == {}  # alles auskommentiert
    data = tomllib.loads(_uncomment(text))
    assert HeimdallConfig.model_validate(data) == HeimdallConfig()
    assert "# limit_5h =" in text and "# Lokale Vorauswertung" in text


def test_init_config_keeps_pyproject_values(project: Path) -> None:
    res = init_config(project, fetch=_tags(QWEN))
    assert res.path.is_file()
    cfg = load_config(project)
    assert cfg.budget.limit_5h == 500_000 and cfg.gate.min_changed_lines == 3
    assert cfg.gate.build_commands == HeimdallConfig().gate.build_commands


def test_existing_file_needs_force(project: Path) -> None:
    init_config(project, fetch=_offline)
    with pytest.raises(ValueError, match="--force"):
        init_config(project, fetch=_offline)
    init_config(project, force=True, fetch=_offline)


def test_auto_model_picks_single_suitable_model(project: Path) -> None:
    res = init_config(project, auto_model=True, fetch=_tags(QWEN, EMBED, BIG))
    assert res.model.status == "auto" and res.active_model == "qwen2.5:3b"
    assert load_config(project).ollama.model == "qwen2.5:3b"
    assert "[ollama]" in res.path.read_text(encoding="utf-8").splitlines()
    assert doctor.check_ollama(load_config(project), _tags(QWEN)).level is Level.OK


def test_ambiguous_models_are_not_auto_picked(project: Path) -> None:
    other = ("phi3:mini", "phi3", "3.8B")
    res = init_config(project, auto_model=True, fetch=_tags(QWEN, other))
    assert res.model.status == "missing" and res.active_model == DEFAULT
    assert "ollama pull" in res.hint
    assert load_config(project).ollama.model == DEFAULT


def test_without_flag_only_hints(project: Path) -> None:
    res = init_config(project, fetch=_tags(QWEN))
    assert res.model.detected == "qwen2.5:3b" and "--auto-model" in res.hint
    assert load_config(project).ollama.model == DEFAULT


def test_suitable_excludes_embeddings_and_large_models() -> None:
    models = [
        LocalModel(name="qwen2.5:3b", family="qwen2", params_b=3.1),
        LocalModel(name="nomic-embed-text:latest", family="nomic-bert", params_b=0.137),
        LocalModel(name="llama3.3:70b", family="llama", params_b=70.6),
        LocalModel(name="custom:latest"),
    ]
    assert suitable(models) == ["qwen2.5:3b", "custom:latest"]


def test_check_model_states() -> None:
    assert check_model(OllamaConfig(), _offline).status == "offline"
    assert check_model(OllamaConfig(enabled=False), _offline).status == "disabled"
    assert check_model(OllamaConfig(model="qwen2.5:3b"), _tags(QWEN)).status == "ok"


def test_doctor_points_to_auto_model(project: Path) -> None:
    f = doctor.check_ollama(HeimdallConfig(root=project), _tags(QWEN, EMBED))
    assert f.level is Level.WARN and f.fix is not None
    assert "--auto-model" in f.fix and "qwen2.5:3b" in f.fix


def test_cli_init_config_json(
    project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("heimdall.initconfig.http_get_json", _offline)
    assert main(["--root", str(project), "--json", "init-config"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["model"]["status"] == "offline" and data["path"].endswith("config.toml")
    assert main(["--root", str(project), "init-config"]) == 1


def test_auto_model_on_existing_file_patches_only_model(project: Path) -> None:
    init_config(project, fetch=_offline)
    path = project / ".heimdall" / "config.toml"
    own = path.read_text(encoding="utf-8").replace("# [budget]\n", "[budget]\nlimit_5h = 42\n")
    path.write_text(own, encoding="utf-8")

    res = init_config(project, auto_model=True, fetch=_tags(QWEN))
    assert res.written and res.model.status == "auto" and res.backup is not None
    new = path.read_text(encoding="utf-8")
    assert load_config(project).budget.limit_5h == 42  # Nutzerwert bleibt
    assert load_config(project).ollama.model == "qwen2.5:3b"
    changed = [(a, b) for a, b in zip(own.splitlines(), new.splitlines(), strict=True) if a != b]
    assert changed == [
        ("# [ollama]", "[ollama]"),
        (f'# model = "{DEFAULT}"', 'model = "qwen2.5:3b"'),
    ]

    again = init_config(project, auto_model=True, fetch=_tags(QWEN))  # Modell jetzt ok
    assert not again.written and path.read_text(encoding="utf-8") == new


def test_force_writes_backup(project: Path) -> None:
    init_config(project, fetch=_offline)
    path = project / ".heimdall" / "config.toml"
    path.write_text("[budget]\nlimit_5h = 42\n", encoding="utf-8")
    res = init_config(project, force=True, fetch=_offline)
    assert res.backup is not None
    assert res.backup.read_text(encoding="utf-8") == "[budget]\nlimit_5h = 42\n"
