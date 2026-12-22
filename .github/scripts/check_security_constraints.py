"""Check both test locks and keep vulnerable optional stacks out of unrelated extras."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


def pins(path: Path) -> list[tuple[str, str]]:
    # uv exports exact pins followed by optional environment markers and hash continuations.
    packages = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and line[0].isalnum() and "==" in line:
            name, version = line.rstrip(" \\").split("==", 1)
            packages.append((canonicalize_name(name), version.split(";")[0].strip()))
    if not packages:
        raise SystemExit(f"No package pins found in {path}")
    return packages


def main(isolated: Path) -> None:
    config = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    rules = [Requirement(req) for req in config["tool"]["uv"]["constraint-dependencies"]]
    lock = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))
    errors = []
    for source, packages in (
        ("uv.lock", [(p["name"], p["version"]) for p in lock["package"] if "version" in p]),
        ("acceptance/requirements.txt", pins(Path("acceptance/requirements.txt"))),
    ):
        for name, version in packages:
            for rule in rules:
                if canonicalize_name(rule.name) == name and version not in rule.specifier:
                    errors.append(f"{source}: {name} {version} violates {rule}")

    for name, version in pins(isolated):
        if name in {"chromadb", "orjson", "pillow"}:
            errors.append(f"{name} {version} present even without the chroma and llamaindex extras")
    if errors:
        raise SystemExit("\n".join(errors))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
