"""Runs each adapter's tests on the oldest client version its extra allows (README.md, V7). Needs uv and Linux.

A suite that skips itself has shown nothing, so an extra passes only when tests ran and none failed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path

TESTS = {
    "pgvector": "test_backends.py -k pgvector",
    "chroma": "test_backends.py test_chroma_probe.py -k chroma",
    "elasticsearch": "test_search_engines.py",
    "opensearch": "test_search_engines.py",
    "qdrant": "test_qdrant.py",
    "milvus": "test_milvus.py",
    "mongodb": "test_mongodb.py",
    "weaviate": "test_weaviate.py",
    "redis": "test_redis_vector.py test_shared_cache.py",
    "lancedb": "test_lancedb.py",
    "langchain": "test_frameworks.py -k langchain",
    "llamaindex": "test_frameworks.py -k llama",
    "haystack": "test_haystack.py",
    "mcp": "test_mcp.py",
    "otel": "test_caching_events.py",
    "cedar": "test_cedar.py",
    "faiss": "test_faiss.py",
    "casbin": "test_casbin.py",
    "vespa": "test_vespa.py",
    "pinecone": "test_pinecone.py",
    "cassandra": "test_cassandra.py",
    "server": "test_server.py",
}


def main() -> None:
    declared = tomllib.loads(Path("pyproject.toml").read_text())["project"]["optional-dependencies"]
    missing = set(declared) - set(TESTS) - {"dev", "docs", "all"}
    result: dict[str, dict] = {"extras without a test here": sorted(missing)}  # type: ignore[dict-item]
    for extra, tests in TESTS.items():
        with tempfile.TemporaryDirectory() as tmp:
            env, python = {**os.environ, "VIRTUAL_ENV": tmp}, f"{tmp}/bin/python"  # named: Kaggle sets UV_SYSTEM_PYTHON

            def run(*cmd: str, env=env) -> subprocess.CompletedProcess:
                return subprocess.run(cmd, env=env, capture_output=True, text=True)

            run("uv", "venv", "-q", "--clear", "--python", "3.12", tmp)
            made = run(
                "uv", "pip", "install", "--python", python, "-q", "--resolution", "lowest-direct", "-e", f".[{extra}]"
            )
            more = ["pytest>=8.2", "hypothesis>=6.100", *(["opentelemetry-sdk"] if extra == "otel" else [])]
            made2 = run(
                "uv",
                "pip",
                "install",
                "--python",
                python,
                "-q",
                *more,
                *(["httpx"] if extra in ("server", "mcp") else []),
            )
            names = [re.split(r"[\[><=]", d)[0].lower() for d in declared[extra]]
            frozen = run("uv", "pip", "freeze", "--python", python).stdout.lower().splitlines()
            versions = [f for f in frozen if f.split("==")[0] in names]
            files, _, pick = tests.partition(" -k ")
            t = run(
                f"{tmp}/bin/python",
                "-m",
                "pytest",
                "-q",
                "-rfEs",
                "--no-header",
                "--tb=short",
                "-p",
                "no:cacheprovider",
                *(f"tests/{f}" for f in files.split()),
                *(["-k", pick] if pick else []),
            )
            counts = {
                w: int(n)
                for n, w in re.findall(
                    r"(\d+) (passed|failed|skipped|errors?)", t.stdout.splitlines()[-1] if t.stdout else ""
                )
            }
            ok = t.returncode == 0 and counts.get("passed", 0) > 0
            result[extra] = {"versions": versions, **counts, "pass": ok}
            if not ok:
                result[extra]["output"] = (made.stderr + made2.stderr)[-1500:] + t.stdout[-5000:] + t.stderr[-1000:]
            print(extra, json.dumps(result[extra], indent=1), flush=True)
            Path("oldest.json").write_text(json.dumps(result, indent=1))
    raise SystemExit(any(isinstance(r, dict) and not r["pass"] for r in result.values()))


if __name__ == "__main__":
    main()
