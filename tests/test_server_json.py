"""server.json, the entry for the directory of MCP servers, describes this version of this package."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

import wardowl
from wardowl import cli

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "server.json"

pytestmark = pytest.mark.skipif(not SERVER.exists(), reason="the source distribution does not hold server.json")


def test_the_entry_names_this_package_and_this_version():
    entry = json.loads(SERVER.read_text(encoding="utf-8"))
    (package,) = entry["packages"]
    assert entry["version"] == package["version"] == wardowl.__version__
    assert package["identifier"] == "wardowl"
    assert len(entry["description"]) <= 100  # the directory refuses a longer one
    # The directory reads this line in the README on PyPI, to see that the package's owner agrees.
    assert f"<!-- mcp-name: {entry['name']} -->" in (ROOT / "README.md").read_text(encoding="utf-8")


def test_the_entry_installs_what_every_store_needs():
    (package,) = json.loads(SERVER.read_text(encoding="utf-8"))["packages"]
    (extra,) = package["runtimeArguments"]
    extras = re.fullmatch(rf"wardowl\[([a-z,]+)\]=={re.escape(wardowl.__version__)}", extra["value"])
    assert extras is not None
    wanted = {"mcp", "server", *cli._STORES}
    assert set(extras[1].split(",")) == wanted
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert wanted <= set(project["optional-dependencies"])


def test_the_entry_starts_the_command(tmp_path, capsys):
    pytest.importorskip("mcp.server.mcpserver")
    (package,) = json.loads(SERVER.read_text(encoding="utf-8"))["packages"]
    missing = tmp_path / "wardowl.toml"
    command = [a.get("value") or a["name"] for a in package["packageArguments"]]
    assert cli.main([*command, str(missing)]) == 2
    assert f"{missing} cannot be read" in capsys.readouterr().err
