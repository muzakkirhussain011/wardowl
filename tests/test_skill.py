"""The guide for AI coding tools is a valid Agent Skill, and its code runs against this wardowl."""

from __future__ import annotations

import importlib
import re
import tomllib
from pathlib import Path

import pytest

import wardowl

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "wardowl" / "SKILL.md"

pytestmark = pytest.mark.skipif(not SKILL.exists(), reason="the source distribution does not hold the skill")


def _text() -> str:
    return SKILL.read_text(encoding="utf-8")


def test_the_front_matter_follows_the_agent_skills_specification():
    front = _text().split("---\n")[1]
    fields = dict(line.split(": ", 1) for line in front.strip().splitlines())
    assert fields["name"] == SKILL.parent.name
    assert 1 <= len(fields["description"]) <= 1024
    assert len(fields["compatibility"]) <= 500


def test_its_code_runs_and_its_leak_test_passes_only_with_the_permission_layer():
    pattern, leak_test = re.findall(r"```python\n(.*?)```", _text(), flags=re.DOTALL)
    names: dict = {}
    exec(compile(pattern, str(SKILL), "exec"), names)  # noqa: S102 - the repository's own file
    assert names["context"] == ["Annual leave is 25 days."]

    exec(compile(leak_test, str(SKILL), "exec"), names)  # noqa: S102
    check = names["test_each_user_gets_only_what_they_may_read"]
    check()

    everyone = wardowl.FunctionAuthorizer(lambda subject, hits, action: [True] * len(hits))
    names["retriever"] = wardowl.PermissionedRetriever(names["backend"], everyone)
    with pytest.raises(AssertionError):
        check()


def test_every_authorizer_and_extra_it_names_exists():
    text = _text()
    for module, name in re.findall(r"`(wardowl\.authorizers\.\w+)\.(\w+)`", text):
        source = (ROOT / module.replace(".", "/")).with_suffix(".py").read_text(encoding="utf-8")
        assert f"class {name}" in source, f"{module}.{name}"
    syncs = re.findall(r"`(wardowl\.sync(?:\.\w+)?)\.([A-Z]\w+)`", text)
    assert {name for _, name in syncs} == {"GoogleDriveACL", "ConfluenceACL", "JiraACL", "AccessLevels"}
    for module, name in syncs:
        assert hasattr(importlib.import_module(module), name), f"{module}.{name}"
    for name in ("MetadataACLAuthorizer", "AllOf", "TenantAuthorizer", "AuthorizationError", "SearchError"):
        assert name in text
        assert hasattr(importlib.import_module("wardowl"), name)
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    named = re.search(r"The extras for stores are(.*?)\n3\.", text, flags=re.DOTALL)
    assert named
    assert set(re.findall(r"`(\w+)`", named.group(1))) <= set(extras)
