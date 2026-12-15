import json
import tomllib
from pathlib import Path

from heimdall import __version__

ROOT = Path(__file__).parent.parent


def test_versions_are_in_sync() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert project["version"] == plugin["version"] == __version__
    assert f"## [{__version__}]" in changelog
