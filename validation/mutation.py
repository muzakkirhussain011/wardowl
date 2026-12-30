"""Plants small faults in the code that decides who reads what, and checks that a test fails (README.md, V6).

    python validation/mutation.py --hours 8 --workers 4
    python validation/mutation.py --again mutation.json --out again.json   # only what no test noticed before

Run it from a checkout with every extra installed. Tests that need a server skip themselves, so the share caught here
is a lower bound on what CI catches. Tests that fail without a fault, alone or under the same load, are left out.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

MODULES = ["authz", "filters", "retriever", "caching", "fusion"]
SWAP = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.And: ast.Or,
    ast.Or: ast.And,
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
}


def faults(tree: ast.Module) -> list[tuple]:
    """Every fault as (line, last line, what, apply), in an order that depends only on the source."""
    found: list[tuple] = []

    def visit(node: ast.AST, first: int) -> None:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            return
        if isinstance(node, ast.stmt):
            first = node.lineno

        def add(at: ast.AST, what: str, apply) -> None:
            found.append((first if at is node else at.lineno, at.end_lineno, what, apply))

        if isinstance(node, ast.Compare):
            for i, op in enumerate(node.ops):
                if new := SWAP.get(type(op)):
                    add(
                        node,
                        f"{type(op).__name__} -> {new.__name__}",
                        lambda n=node, i=i, new=new: n.ops.__setitem__(i, new()),
                    )
        elif isinstance(node, (ast.BoolOp, ast.BinOp)) and (new := SWAP.get(type(node.op))):
            add(node, f"{type(node.op).__name__} -> {new.__name__}", lambda n=node, new=new: setattr(n, "op", new()))
        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            add(node, f"{node.value} -> {not node.value}", lambda n=node: setattr(n, "value", not n.value))
        elif isinstance(node, ast.Constant) and isinstance(node.value, int):
            add(node, f"{node.value} -> {node.value + 1}", lambda n=node: setattr(n, "value", n.value + 1))
        if isinstance(node, (ast.If, ast.While, ast.IfExp)) and not (
            isinstance(node.test, ast.Compare) and len(node.test.ops) == 1
        ):

            def negate(n=node) -> None:
                n.test = (
                    n.test.operand
                    if isinstance(n.test, ast.UnaryOp) and isinstance(n.test.op, ast.Not)
                    else (ast.UnaryOp(ast.Not(), n.test))
                )

            found.append((first, node.test.end_lineno, "condition negated", negate))
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            for i, s in enumerate(block if isinstance(block, list) else ()):
                if isinstance(s, ast.Raise) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)):
                    add(s, f"removed: {ast.unparse(s)[:70]}", lambda b=block, i=i: b.__setitem__(i, ast.Pass()))
        for child in ast.iter_child_nodes(node):
            visit(child, first)

    visit(tree, 1)
    return found


def faulty(source: str, number: int | None) -> str:
    tree = ast.parse(source)
    if number is not None:
        faults(tree)[number][3]()
    return ast.unparse(ast.fix_missing_locations(tree))


def pytest(root: Path, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess | None:
    env = {**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
    p = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider", *args],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, 9)
        p.communicate()
        return None
    return subprocess.CompletedProcess(p.args, p.returncode, out)


def wilson(k: int, n: int) -> list[float]:
    p, z = k / n, 1.96
    mid, half = p + z * z / (2 * n), z * (p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5
    return [round((mid - half) / (1 + z * z / n), 4), round((mid + half) / (1 + z * z / n), 4)]


def main() -> None:
    a = argparse.ArgumentParser()
    a.add_argument("--hours", type=float, default=8)
    a.add_argument("--workers", type=int, default=4)
    a.add_argument("--limit", type=int)
    a.add_argument("--out", default="mutation.json")
    a.add_argument("--again", help="the results of an earlier run: plant only the faults no test noticed there")
    args = a.parse_args()
    repo, began, tmp = Path.cwd(), time.time(), Path(tempfile.mkdtemp())
    roots = [tmp / f"w{i}" for i in range(args.workers)]
    for r in roots:
        shutil.copytree(repo, r, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__", ".hypothesis"))
    where = subprocess.run(
        [sys.executable, "-c", "import wardowl; print(wardowl.__file__)"],
        cwd=roots[0],
        env={**os.environ, "PYTHONPATH": str(roots[0])},
        capture_output=True,
        text=True,
    ).stdout
    if str(roots[0]) not in where:
        raise SystemExit(f"the copies are not what the tests import: {where}")

    from coverage import CoverageData

    first = pytest(roots[0], "-rA", "--durations=0", "-vv", "--cov=wardowl", "--cov-context=test", "--cov-report=")
    took = {m[2]: 0.0 for m in re.finditer(r"^(PASSED) (tests/\S.*?)$", first.stdout, re.M)}
    for m in re.finditer(r"^([\d.]+)s \w+\s+(tests/.*)$", first.stdout, re.M):
        if m[2] in took:
            took[m[2]] += float(m[1])
    print(first.stdout[-600:], f"\n{len(took)} tests pass", flush=True)
    data = CoverageData(str(roots[0] / ".coverage"))
    data.read()
    reached = {m: data.contexts_by_lineno(str(roots[0] / "wardowl" / f"{m}.py")) for m in MODULES}
    sources = {m: (repo / "wardowl" / f"{m}.py").read_text(encoding="utf-8") for m in MODULES}

    # The same code, rewritten but without a fault, under the same load: what fails here says nothing about a fault.
    for r in roots:
        for m in MODULES:
            (r / "wardowl" / f"{m}.py").write_text(faulty(sources[m], None), encoding="utf-8")
    unstable: set[str] = set()

    def control(r: Path) -> None:
        for _ in range(2):
            (r / "ids").write_text("\n".join(took))
            unstable.update(
                re.findall(r"^(?:FAILED|ERROR) (tests/.*?)(?: - .*)?$", pytest(r, "-rfE", "@ids").stdout, re.M)
            )

    ts = [threading.Thread(target=control, args=(r,)) for r in roots]
    [t.start() for t in ts], [t.join() for t in ts]
    usable = sorted(set(took) - unstable, key=lambda t: took[t])
    print(f"{len(unstable)} left out: {sorted(unstable)}", flush=True)

    todo = [(m, i, *f[:3]) for m in MODULES for i, f in enumerate(faults(ast.parse(sources[m])))]
    total = len(todo)
    if args.again:  # a fault is known by its line and what it changes, so a line can bring back a few caught ones
        old = json.loads(Path(args.again).read_text(encoding="utf-8"))["results"]
        missed = {(o["module"], o["line"], o["fault"]) for o in old if o["outcome"] in ("SURVIVED", "not reached")}
        todo = [x for x in todo if (x[0], x[2], x[4]) in missed]
        print(f"{len(todo)} faults planted again for {len(missed)} that no test noticed", flush=True)
    random.Random(20261229).shuffle(todo)
    todo, results, lock = todo[: args.limit], [], threading.Lock()
    queue = iter(todo)

    def work(r: Path) -> None:
        while time.time() - began < args.hours * 3600:
            with lock:
                item = next(queue, None)
            if item is None:
                return
            m, number, line, last, what = item
            names = set().union(*(reached[m].get(x, []) for x in range(line, last + 1)))
            tests = usable if "" in names else [t for t in usable if t in {n.split("|")[0] for n in names}]
            if args.again and not tests:
                tests = usable  # a class or decorator line runs at import, which no single test is credited with
            outcome, by = "not reached", None
            if tests:
                (r / "ids").write_text("\n".join(tests))
                (r / "wardowl" / f"{m}.py").write_text(faulty(sources[m], number), encoding="utf-8")
                run = pytest(r, "-x", "-rfE", "@ids", timeout=120 + 5 * sum(took[t] for t in tests))
                outcome = "timeout" if run is None else "SURVIVED" if run.returncode == 0 else "caught"
                if outcome == "caught":
                    hit = re.search(r"^(?:FAILED|ERROR) (.*)$", run.stdout, re.M)
                    by = hit[1][:160] if hit else run.stdout[-300:]
                (r / "wardowl" / f"{m}.py").write_text(faulty(sources[m], None), encoding="utf-8")
            with lock:
                results.append(
                    {"module": m, "line": line, "fault": what, "outcome": outcome, "tests": len(tests), "by": by}
                )
                if len(results) % 50 == 0 or outcome in ("SURVIVED", "not reached"):
                    print(len(results), "/", len(todo), m, line, what, outcome, flush=True)
                    save()

    def save() -> None:
        summary = {}
        for m in [*MODULES, "all"]:
            part = [r for r in results if m in (r["module"], "all")]
            caught = sum(r["outcome"] in ("caught", "timeout") for r in part)
            if part:
                summary[m] = {
                    "tried": len(part),
                    "caught": caught,
                    "timeouts": sum(r["outcome"] == "timeout" for r in part),
                    "share": round(caught / len(part), 4),
                    "95%": wilson(caught, len(part)),
                }
        body = {
            "faults possible": total,
            "tests used": len(usable),
            "left out": sorted(unstable),
            "summary": summary,
            "results": sorted(results, key=lambda r: (r["module"], r["line"])),
        }
        Path(repo / args.out).write_text(json.dumps(body, indent=1))

    ts = [threading.Thread(target=work, args=(r,)) for r in roots]
    [t.start() for t in ts], [t.join() for t in ts]
    save()
    print(json.dumps(json.loads(Path(repo / args.out).read_text())["summary"], indent=1))


if __name__ == "__main__":
    main()
