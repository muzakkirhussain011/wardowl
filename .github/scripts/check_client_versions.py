"""Run each adapter's tests on the oldest client its extra allows, or on the newest one there is.

CI's other jobs install the clients in uv.lock, which holds one version of each. They leave every minimum
in pyproject.toml untested, and also a new release that another extra does not allow yet, although
`pip install "wardowl[extra]"` installs it. Each extra gets an environment of its own here, with its own
packages at their minimum, or with everything at its newest. An extra passes only when tests ran and none
failed: a suite that skips itself has shown nothing. For the oldest, the minimum itself must be installed.

    python .github/scripts/check_client_versions.py oldest|newest [EXTRA ...]

Needs uv. Tests that need a server skip themselves unless its WARDOWL_TEST_* variable is set.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Each extra's tests, and what they import beyond the extra.
TESTS: dict[str, tuple[str, list[str]]] = {
    "pgvector": ("test_backends.py -k pgvector", []),
    "chroma": ("test_backends.py test_chroma_probe.py -k chroma", []),
    "elasticsearch": ("test_search_engines.py", []),
    "opensearch": ("test_search_engines.py", []),
    "qdrant": ("test_qdrant.py", []),
    "milvus": ("test_milvus.py", []),
    "mongodb": ("test_mongodb.py", []),
    "weaviate": ("test_weaviate.py", []),
    "redis": ("test_redis_vector.py test_shared_cache.py", []),
    "lancedb": ("test_lancedb.py", []),
    "langchain": ("test_frameworks.py -k langchain", ["numpy"]),
    "llamaindex": ("test_frameworks.py -k llama", []),
    "haystack": ("test_haystack.py", ["docstring-parser"]),
    "mcp": ("test_mcp.py", ["httpx"]),
    "otel": ("test_caching_events.py", ["opentelemetry-sdk"]),
    "cedar": ("test_cedar.py", []),
    "faiss": ("test_faiss.py", []),
    "casbin": ("test_casbin.py", []),
    "vespa": ("test_vespa.py", []),
    "pinecone": ("test_pinecone.py", []),
    "cassandra": ("test_cassandra.py", []),
    "server": ("test_server.py", ["httpx"]),
}
NOT_ADAPTERS = {"dev", "docs"}


def minimums(requirements: list[str]) -> dict[str, str]:
    found = (re.fullmatch(r"([\w.-]+)(?:\[[^\]]*\])?>=([\d.]+)", r) for r in requirements)
    return {m[1].lower(): m[2] for m in found if m}


def check(extra: str, requirements: list[str], oldest: bool) -> str | None:
    """The reason the extra fails, or None."""
    tests, more = TESTS[extra]
    wanted = minimums(requirements)
    if not wanted:
        return "no minimum found in pyproject.toml"
    with tempfile.TemporaryDirectory() as tmp:
        python = f"{tmp}/bin/python"

        def run(*command: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(command, capture_output=True, text=True)  # noqa: S603 - fixed commands

        # --no-config: the project's own uv constraints would raise some of the minimums.
        install = ("uv", "pip", "install", "--quiet", "--no-config", "--python", python)
        # Pinned by the second install as well, so that a test tool cannot change what is being tested.
        steps = [
            ("uv", "venv", "--quiet", "--no-config", "--clear", "--python", "3.12", tmp),
            (*install, "--resolution", "lowest-direct" if oldest else "highest", "-e", f".[{extra}]"),
        ]
        for step in steps:
            made = run(*step)
            if made.returncode:
                return made.stderr[-3000:]
        frozen = dict(
            line.split("==") for line in run("uv", "pip", "freeze", "--python", python).stdout.split() if "==" in line
        )
        pins = [f"{name}=={frozen[name]}" for name in wanted if name in frozen]
        for name, low in wanted.items() if oldest else ():
            if not f"{frozen.get(name, 'nothing')}.".startswith(f"{low}."):
                return f"installed {name} {frozen.get(name)}, not the minimum {low}"
        made = run(*install, "pytest>=8.2", "hypothesis>=6.100", *more, *pins)
        if made.returncode:
            return made.stderr[-3000:]
        files, _, pick = tests.partition(" -k ")
        done = run(
            python, "-m", "pytest", "-q", "-rf", "--no-header", "--tb=short", "-p", "no:cacheprovider",
            *(f"tests/{f}" for f in files.split()), *(["-k", pick] if pick else []),
        )  # fmt: skip
        last = (done.stdout.strip() or done.stderr.strip() or "no output").splitlines()[-1]
        print(f"{extra}: {', '.join(pins)}: {last}", flush=True)
        return (
            None
            if done.returncode == 0 and re.search(r"\d+ passed", last)
            else done.stdout[-6000:] + done.stderr[-1000:]
        )


def main(which: str, chosen: list[str]) -> None:
    extras = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    if untested := set(extras) - set(TESTS) - NOT_ADAPTERS:
        raise SystemExit(f"no tests are named here for the extras {sorted(untested)}")
    names = chosen or list(TESTS)
    # uv keeps what it learns about Python in a cache. Started together on an empty one, two of the
    # environments below have failed to write the same entry, so one call fills it first.
    subprocess.run(("uv", "python", "find", "--quiet", "--no-config", "--system", "3.12"), check=True)  # noqa: S607
    with ThreadPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
        reasons = dict(zip(names, pool.map(lambda e: check(e, extras[e], which == "oldest"), names), strict=True))
    failed = {name: reason for name, reason in reasons.items() if reason}
    for name, reason in failed.items():
        print(f"\n===== {name}\n{reason}")
    if failed:
        raise SystemExit(f"{len(failed)} of {len(names)} extras fail on their {which} clients: {', '.join(failed)}")
    print(f"All {len(names)} extras pass on their {which} clients.")


if __name__ == "__main__":
    if sys.argv[1:2] not in (["oldest"], ["newest"]):
        raise SystemExit(__doc__)
    main(sys.argv[1], sys.argv[2:])
