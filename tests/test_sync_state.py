"""The state file of `wardowl sync`: after a crash at any moment it lists every chunk that the store may hold.

Crashes are real where it says so: another Python process that is killed. The random test makes them by copying
the files as they are at that moment, which is what a killed process leaves behind.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import pytest

from wardowl.sync import _state
from wardowl.sync._state import Item, StateError, SyncState

TARGET = "postgresql://ann:hunter2@db.example/docs"
WIKI, JIRA = "confluence:example", "jira:example"

Call = tuple[str, list[Any]]


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "sync.state"


def wal(path: Path) -> Path:
    return path.with_name(path.name + "-wal")


def hurried(state: SyncState) -> SyncState:
    """For many calls: do not wait for the disk. A killed process loses nothing that it gave to the system."""
    state._db.execute("PRAGMA synchronous = OFF")
    return state


class Model:
    """What the state file must say, in a dict."""

    def __init__(self) -> None:
        self.held: dict[tuple[str, str], tuple[Item | None, frozenset[str]]] = {}
        self.new = True

    def copy(self) -> Model:
        other = Model()
        other.held, other.new = dict(self.held), self.new
        return other

    def plan(self, source: str, item_id: str, ids: Collection[str]) -> None:
        others = {i for key, (_, listed) in self.held.items() if key != (source, item_id) for i in listed}
        if others & set(ids):
            raise StateError
        self.held[source, item_id] = (None, self.held.get((source, item_id), (None, frozenset()))[1] | set(ids))
        self.new = self.new and not ids

    def stored(self, source: str, item_id: str, version: str, digest: str, ids: Collection[str]) -> None:
        if (source, item_id) not in self.held:
            raise StateError
        before, listed = self.held[source, item_id]
        if not set(ids) <= listed or (before and (before.digest != digest or listed != set(ids))):
            raise StateError
        self.held[source, item_id] = (Item(version, digest), frozenset(ids))

    def forgotten(self, source: str, item_id: str) -> None:
        if self.held.get((source, item_id), (Item("", ""),))[0]:
            raise StateError
        del self.held[source, item_id]

    def view(self) -> Any:
        sources = sorted({source for source, _ in self.held})
        return (
            self.new,
            {
                source: (
                    {i: item for (s, i), (item, _) in self.held.items() if s == source and item},
                    sorted(i for (s, i), (item, _) in self.held.items() if s == source and not item),
                    {i: listed for (s, i), (_, listed) in self.held.items() if s == source},
                )
                for source in sources
            },
        )


def view(state: SyncState) -> Any:
    """Everything that the state file says, in the form of `Model.view`."""
    found = {}
    for source in state.sources():
        items, unfinished = state.items(source), state.unfinished(source)
        for item_id in (*items, *unfinished):
            assert state.item(source, item_id) == items.get(item_id)
        found[source] = (items, unfinished, {i: state.chunks(source, i) for i in (*items, *unfinished)})
    return state.new, found


def after(*calls: Call) -> Any:
    model = Model()
    for name, args in calls:
        getattr(model, name)(*args)
    return model.view()


# ---- each method --------------------------------------------------------------------------------


def test_an_item_from_its_first_write_to_its_deletion(path: Path) -> None:
    with SyncState(path, TARGET) as state:
        assert (state.sources(), state.items(WIKI), state.unfinished(WIKI)) == ([], {}, [])
        assert (state.item(WIKI, "1"), state.chunks(WIKI, "1")) == (None, frozenset())

        state.plan(WIKI, "1", ["1:0", "1:1", "1:2"])
        assert (state.item(WIKI, "1"), state.items(WIKI), state.unfinished(WIKI)) == (None, {}, ["1"])
        assert state.chunks(WIKI, "1") == {"1:0", "1:1", "1:2"}

        state.stored(WIKI, "1", "v1", "d1", ["1:0", "1:1", "1:2"])
        assert (state.item(WIKI, "1"), state.unfinished(WIKI)) == (Item("v1", "d1"), [])
        assert state.items(WIKI) == {"1": Item("v1", "d1")}

        state.plan(WIKI, "1", ["1:0", "1:3"])  # the store may now hold the old chunks and the new ones
        assert (state.item(WIKI, "1"), state.unfinished(WIKI)) == (None, ["1"])
        assert state.chunks(WIKI, "1") == {"1:0", "1:1", "1:2", "1:3"}
        state.stored(WIKI, "1", "v2", "d2", ["1:0", "1:3"])
        assert (state.item(WIKI, "1"), state.chunks(WIKI, "1")) == (Item("v2", "d2"), {"1:0", "1:3"})

    with SyncState(path, TARGET, create=False) as state:
        assert (state.item(WIKI, "1"), state.chunks(WIKI, "1")) == (Item("v2", "d2"), {"1:0", "1:3"})
        state.plan(WIKI, "1", ())  # its chunks are about to be deleted
        assert (state.item(WIKI, "1"), state.unfinished(WIKI)) == (None, ["1"])
        assert state.chunks(WIKI, "1") == {"1:0", "1:3"}
        state.forgotten(WIKI, "1")
        assert (state.sources(), state.unfinished(WIKI), state.chunks(WIKI, "1")) == ([], [], frozenset())
        state.plan(JIRA, "1", ["1:0"])  # the ids are free again
        assert state.chunks(JIRA, "1") == {"1:0"}


def test_ids_of_every_unfinished_write_stay_listed(path: Path) -> None:
    for n in range(4):
        with SyncState(path, TARGET) as state:
            state.plan(WIKI, "1", [f"1:{n}"])
    with SyncState(path, TARGET) as state:
        assert state.chunks(WIKI, "1") == {"1:0", "1:1", "1:2", "1:3"}
        state.stored(WIKI, "1", "v", "d", [])  # a page without text has no chunks, and is complete
        assert (state.item(WIKI, "1"), state.chunks(WIKI, "1")) == (Item("v", "d"), frozenset())


def test_new_until_the_first_chunk_id_is_planned(path: Path) -> None:
    for _ in range(2):  # a pass that refused the store leaves the file behind, and the next must refuse it too
        with SyncState(path, TARGET) as state:
            assert state.new
    with SyncState(path, TARGET) as state:
        state.plan(WIKI, "1", [])
        assert state.new
        state.plan(WIKI, "1", ["1:0"])
        assert not state.new
        state.forgotten(WIKI, "1")
        assert not state.new
    with SyncState(path, TARGET) as state:
        assert not state.new


def test_sources_are_apart(path: Path) -> None:
    with SyncState(path, TARGET) as state:
        for source in (WIKI, JIRA):
            state.plan(source, "1", [f"{source}:1:0"])
        state.stored(JIRA, "1", "v", "d", [f"{JIRA}:1:0"])
        assert state.sources() == [WIKI, JIRA]
        assert (state.item(WIKI, "1"), state.item(JIRA, "1")) == (None, Item("v", "d"))
        assert (state.unfinished(WIKI), state.unfinished(JIRA)) == (["1"], [])
        assert (state.items(WIKI), state.items(JIRA)) == ({}, {"1": Item("v", "d")})
        assert state.chunks(WIKI, "1") == {f"{WIKI}:1:0"}
        state.forgotten(WIKI, "1")
        assert state.sources() == [JIRA]


@pytest.mark.parametrize("source", [WIKI, JIRA])
def test_an_id_belongs_to_one_item(path: Path, source: str) -> None:
    with SyncState(path, TARGET) as state:
        state.plan(WIKI, "1", ["1:0", "1:1"])
        state.plan(source, "2", ["2:0"])
        state.stored(source, "2", "v", "d", ["2:0"])
        before = view(state)
        for item_id in ("2", "3"):
            with pytest.raises(StateError, match="another item"):
                state.plan(source, item_id, ["2:1", "1:1", "2:2"])
            assert view(state) == before


def test_a_change_of_the_store_without_a_plan_is_an_error(path: Path) -> None:
    with SyncState(path, TARGET) as state:
        state.plan(WIKI, "1", ["1:0", "1:1"])
        with pytest.raises(StateError, match="call plan"):
            state.stored(WIKI, "1", "v1", "d1", ["1:0", "1:1", "1:2"])
        state.stored(WIKI, "1", "v1", "d1", ["1:0", "1:1"])
        before = view(state)
        for version, digest, ids in (
            ("v2", "d2", ["1:0", "1:1"]),
            ("v2", "d1", ["1:0"]),
            ("v2", "d1", ["1:0", "1:1", "1:2"]),
        ):
            with pytest.raises(StateError, match="call plan"):
                state.stored(WIKI, "1", version, digest, ids)
        with pytest.raises(StateError, match="call plan"):
            state.stored(WIKI, "2", "v1", "d1", [])
        for item_id in ("1", "2"):
            with pytest.raises(StateError, match="call plan"):
                state.forgotten(WIKI, item_id)
        assert view(state) == before
        state.stored(WIKI, "1", "v2", "d1", ["1:1", "1:0"])  # the same content under a new version number
        assert state.item(WIKI, "1") == Item("v2", "d1")


def test_arguments_of_the_wrong_kind(path: Path) -> None:
    with SyncState(path, TARGET) as state:
        state.plan(WIKI, "1", ["1:0"])
        wrong: list[Callable[[], object]] = [
            lambda: state.plan(WIKI, "1", "1:0"),
            lambda: state.plan(WIKI, "1", [7]),  # type: ignore[list-item]
            lambda: state.stored(WIKI, "1", "v", "d", "1:0"),
            lambda: state.stored(WIKI, "1", 7, "d", ["1:0"]),  # type: ignore[arg-type]
            lambda: state.stored(WIKI, "1", "v", None, ["1:0"]),  # type: ignore[arg-type]
        ]
        before = view(state)
        for call in wrong:
            with pytest.raises(TypeError):
                call()
        with pytest.raises(StateError, match="not valid text"):
            state.plan(WIKI, "1", ["1:1", "\ud800"])
        assert view(state) == before


def test_a_closed_file(path: Path) -> None:
    state = SyncState(path, TARGET)
    with pytest.raises(KeyError), state:
        raise KeyError
    state.close()
    for call in (lambda: state.items(WIKI), lambda: state.plan(WIKI, "1", []), lambda: state.new):
        with pytest.raises(StateError, match="closed"):
            call()
    assert os.listdir(path.parent) == [path.name]
    SyncState(path, TARGET).close()


def test_nothing_but_ids_versions_and_digests(path: Path) -> None:
    with SyncState(path, TARGET) as state:
        state.plan(WIKI, "1", ["1:0"])
        state.stored(WIKI, "1", "v", "d", ["1:0"])
        content = path.read_bytes() + wal(path).read_bytes()
    assert b"confluence:example" in content
    for part in (b"postgresql", b"hunter2", b"db.example", os.fsencode(path.parent.name)):
        assert part not in content


def test_every_change_is_written_through_to_the_disk(path: Path) -> None:
    # A test cannot cut the power. These are the settings with which SQLite promises to survive it.
    with SyncState(path, TARGET) as state:
        for setting, value in {"journal_mode": "wal", "synchronous": 2, "fullfsync": 1}.items():
            assert state._db.execute(f"PRAGMA {setting}").fetchone() == (value,)


def test_no_call_for_one_item_reads_all_of_them(path: Path) -> None:
    statements: list[str] = []
    with SyncState(path, TARGET) as state:
        state._db.set_trace_callback(statements.append)
        state.plan(WIKI, "1", ["1:0", "1:1"])
        state.plan(WIKI, "1", ["1:2"])
        state.stored(WIKI, "1", "v", "d", ["1:0"])
        state.item(WIKI, "1")
        state.chunks(WIKI, "1")
        state.plan(WIKI, "1", [])
        state.forgotten(WIKI, "1")
        state._db.set_trace_callback(None)
        steps = [
            (statement, row[3])
            for statement in statements
            if statement.startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
            for row in state._db.execute(f"EXPLAIN QUERY PLAN {statement}")
        ]
    assert len(steps) > 10
    assert [s for s in steps if "SCAN" in s[1] and "state" not in s[1]] == []  # the table `state` has one row


# ---- files that are refused ----------------------------------------------------------------------


def another_database(path: Path, mode: str) -> None:
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA journal_mode = {mode}")
    db.execute("CREATE TABLE state (target TEXT)")
    db.commit()
    db.close()


def written(path: Path, target: str = TARGET, version: int | None = None) -> None:
    with hurried(SyncState(path, target)) as state:
        for n in range(30):
            state.plan(WIKI, str(n), [f"{n}:{i}" for i in range(40)])
        if version is not None:
            state._db.execute(f"PRAGMA user_version = {version}")


def cut(path: Path) -> None:
    written(path)
    os.truncate(path, path.stat().st_size // 2)


REFUSED: dict[str, tuple[Callable[[Path], object], str]] = {
    "a text": (lambda p: p.write_bytes(b"[store]\n"), "not a state file"),
    "a long text": (lambda p: p.write_bytes(b"[store]\n" * 2000), "not a state file"),
    "another database": (lambda p: another_database(p, "DELETE"), "not a state file"),
    "another database with a log": (lambda p: another_database(p, "WAL"), "not a state file"),
    "another target": (lambda p: written(p, "another"), "another store or collection"),
    "a newer format": (lambda p: written(p, version=2), "update wardowl"),
    "half a file": (cut, "damaged"),
    "a folder": (lambda p: p.mkdir(), "cannot be"),
}


@pytest.mark.parametrize("create", [True, False])
@pytest.mark.parametrize("case", REFUSED)
def test_a_file_that_is_refused_stays_as_it_is(path: Path, case: str, create: bool) -> None:
    make, message = REFUSED[case]
    make(path)
    before = path.read_bytes() if path.is_file() else None
    with pytest.raises(StateError, match=message) as refusal:
        SyncState(path, TARGET, create=create)
    assert os.listdir(path.parent) == [path.name]
    assert (path.read_bytes() if path.is_file() else None) == before
    assert refusal.value.__suppress_context__ or refusal.value.__context__ is None
    for private in ("sync.state", path.parent.name, "hunter2", "example"):
        assert private not in str(refusal.value)
    if path.is_file():
        os.remove(path)  # nothing holds it open


def test_another_targets_file_keeps_what_a_crash_left_in_it(path: Path, tmp_path: Path) -> None:
    with SyncState(tmp_path / "first", TARGET) as state:
        state.plan(WIKI, "1", ["1:0"])
        left_behind(tmp_path / "first", path)
        before = view(state)
    with pytest.raises(StateError, match="another store"):
        SyncState(path, "another")
    with SyncState(path, TARGET) as state:
        assert view(state) == before


def test_a_missing_file(path: Path) -> None:
    with pytest.raises(StateError, match="no state file"):
        SyncState(path, TARGET, create=False)
    with pytest.raises(StateError, match="cannot be created") as refusal:
        SyncState(path / "sync.state", TARGET)
    assert "sync.state" not in str(refusal.value)
    assert os.listdir(path.parent) == []


def test_an_empty_file_is_a_new_one(path: Path) -> None:
    path.touch()  # as after a crash while the file was created
    with pytest.raises(StateError, match="empty"):
        SyncState(path, TARGET, create=False)
    assert path.read_bytes() == b""
    with SyncState(path, TARGET) as state:
        assert state.new


def test_only_the_owner_can_read_the_files(path: Path) -> None:
    before = os.umask(0)
    try:
        with SyncState(path, TARGET) as state:
            state.plan(WIKI, "1", ["1:0"])
            modes = [file.stat().st_mode & 0o777 for file in (path, wal(path))]
    finally:
        os.umask(before)
    if os.name == "posix":  # Windows gives a file the rights of its folder
        assert modes == [0o600, 0o600]


# ---- other processes -----------------------------------------------------------------------------

# Loads the module alone: importing all of wardowl takes longer than everything else here. Reads one line, and
# answers each finished call with a line. Dies before the statement with the number `last`, if there is one. In a
# hurry, it waits before its last call until it is killed: otherwise a fast machine has made them all by then.
CHILD = """
import importlib.util, json, os, signal, sqlite3, sys
module, path, target, last, hurried, calls = json.loads(sys.stdin.readline())
spec = importlib.util.spec_from_file_location("_state", module)
_state = sys.modules["_state"] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(_state)
count, connect = 0, sqlite3.connect
def traced(statement):
    global count
    if count == last:
        os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))
    count += 1
def connected(*args, **options):
    db = connect(*args, **options)
    db.set_trace_callback(traced)
    return db
sqlite3.connect = connected
try:
    state = _state.SyncState(path, target)
except _state.StateError as error:
    print(error, flush=True)
    sys.exit()
if hurried:
    state._db.execute("PRAGMA synchronous = OFF")
print("open", flush=True)
for left, (name, args) in zip(reversed(range(len(calls))), calls):
    if hurried and not left:
        sys.stdin.readline()
    getattr(state, name)(*args)
    print("done", flush=True)
print("end", flush=True)
sys.stdin.readline()
"""


@contextmanager
def child(
    path: Path, calls: Collection[Call] = (), last: int = -1, hurried: bool = False
) -> Iterator[subprocess.Popen[str]]:
    command = [sys.executable, "-I", "-c", CHILD]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:  # noqa: S603
        try:
            assert process.stdin
            process.stdin.write(json.dumps([_state.__file__, str(path), TARGET, last, hurried, list(calls)]) + "\n")
            process.stdin.flush()
            yield process
        finally:
            process.kill()


def line(process: subprocess.Popen[str]) -> str:
    assert process.stdout
    return process.stdout.readline().strip()


def answered(process: subprocess.Popen[str]) -> list[str]:
    """Its answers up to the last one: `end`, or the one before it was killed."""
    answers = []
    while answer := line(process):
        answers.append(answer)
        if answer == "end":
            break
    return answers


def refused_elsewhere(path: Path) -> None:
    """Another thread and another process cannot open the file, and neither attempt ends the lock."""
    answers: list[str] = []

    def attempt() -> None:
        try:
            SyncState(path, TARGET).close()
            answers.append("open")
        except StateError as error:
            answers.append(str(error))

    for _ in range(2):
        start = time.monotonic()
        thread = threading.Thread(target=attempt)
        thread.start()
        thread.join()
        assert time.monotonic() - start < 2
    with child(path) as process:
        answers.append(line(process))
    assert len(answers) == 3
    assert all("in use by another pass" in answer for answer in answers), answers


def test_one_pass_at_a_time(path: Path) -> None:
    with SyncState(path, TARGET) as state:  # the file is new
        refused_elsewhere(path)
    with hurried(SyncState(path, TARGET)) as state:  # the file is known
        refused_elsewhere(path)
        for n in range(300):  # enough for SQLite to move its log into the file
            state.plan(WIKI, str(n), [f"{WIKI}:{n}:{i}" for i in range(20)])
        refused_elsewhere(path)
        assert len(state.unfinished(WIKI)) == 300
    with child(path) as process:
        assert line(process) == "open"
        with pytest.raises(StateError, match="in use by another pass"):
            SyncState(path, TARGET)
        process.kill()
        process.wait()
        with SyncState(path, TARGET) as state:
            assert len(state.unfinished(WIKI)) == 300


@pytest.mark.parametrize("known", [True, False])
def test_of_several_that_start_together_one_gets_the_file(path: Path, known: bool) -> None:
    for _ in range(8):
        if known:
            SyncState(path, TARGET).close()
        else:
            path.unlink(missing_ok=True)
        together, finished = threading.Barrier(3), threading.Barrier(3)
        opened: list[bool] = []

        def start(
            together: threading.Barrier = together,
            finished: threading.Barrier = finished,
            opened: list[bool] = opened,
        ) -> None:
            state = None
            together.wait()
            try:
                state = SyncState(path, TARGET)
            except StateError:
                pass
            finally:
                opened.append(state is not None)
                finished.wait()
                if state:
                    state.close()

        threads = [threading.Thread(target=start) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(opened) == [False, False, True]


# ---- crashes --------------------------------------------------------------------------------------

LIFE: list[Call] = [
    ("plan", [WIKI, "1", ["1:0", "1:1"]]),
    ("stored", [WIKI, "1", "v1", "d1", ["1:0", "1:1"]]),
    ("plan", [JIRA, "2", ["2:0"]]),
    ("plan", [WIKI, "1", ["1:1", "1:2"]]),
    ("stored", [WIKI, "1", "v2", "d2", ["1:1", "1:2"]]),
    ("stored", [WIKI, "1", "v3", "d2", ["1:1", "1:2"]]),
    ("plan", [WIKI, "1", []]),
    ("forgotten", [WIKI, "1"]),
]


def test_a_process_killed_before_each_statement(tmp_path: Path) -> None:
    """Each statement that reaches SQLite, from the first one on a file that does not exist yet."""
    reached: set[int] = set()
    ended = False
    for first in range(0, 400, 8):
        files = {last: tmp_path / str(last) for last in range(first, first + 8)}
        with ExitStack() as stack:
            processes = {last: stack.enter_context(child(file, LIFE, last)) for last, file in files.items()}
            answers = {last: answered(process) for last, process in processes.items()}
        for last, file in files.items():
            finished = answers[last].count("done")
            reached.add(finished)
            with SyncState(file, TARGET) as state:
                assert view(state) == after(*LIFE[:finished]), (last, answers[last])
        ended = "end" in answers[first]
        if ended:
            break
    assert ended
    assert reached == set(range(len(LIFE) + 1))


def calls_of(rng: random.Random, model: Model, count: int) -> list[Call]:
    """Calls as a pass makes them, and some that it must not make. Applies them to `model`."""
    calls: list[Call] = []
    for _ in range(count):
        source, item_id = rng.choice([WIKI, JIRA]), str(rng.randrange(6))
        before, listed = model.held.get((source, item_id), (None, frozenset()))
        owner = f"{source}:{item_id}" if rng.random() < 0.95 else f"{WIKI}:0"
        ids = [f"{owner}:{n}" for n in range(8) if rng.random() < 0.4]
        kind = rng.choice(["plan", "plan", "stored", "stored", "stored", "forgotten"])
        call: Call
        if kind == "plan":
            call = (kind, [source, item_id, ids])
        elif kind == "forgotten":
            call = (kind, [source, item_id])
        else:
            kept = sorted(i for i in listed if before or rng.random() < 0.7)
            digest = before.digest if before and rng.random() < 0.7 else f"d{rng.randrange(99)}"
            call = (kind, [source, item_id, f"v{rng.randrange(99)}", digest, ids if rng.random() < 0.1 else kept])
        calls.append(call)
        outcome(model, call)
    return calls


def outcome(subject: Any, call: Call) -> bool:
    try:
        getattr(subject, call[0])(*call[1])
    except StateError:
        return False
    return True


def left_behind(path: Path, copy: Path, log: int | None = None) -> None:
    """What a process killed now leaves of its file, with only the first `log` bytes of SQLite's log."""
    shutil.copyfile(path, copy)
    if wal(path).exists():
        shutil.copyfile(wal(path), wal(copy))
        if log is not None:
            os.truncate(wal(copy), log)


@pytest.mark.parametrize("seed", range(20))
def test_random_calls_and_crashes_against_a_dict(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311
    number, model = 0, Model()
    state = hurried(SyncState(tmp_path / "0", TARGET))
    try:
        for _ in range(60):
            path, before = tmp_path / str(number), model.copy()
            start = wal(path).stat().st_size if wal(path).exists() else 0
            call = calls_of(rng, model, 1)[0]
            assert outcome(state, call) == outcome(before.copy(), call), call
            assert view(state) == model.view(), call
            chance = rng.random()
            if chance < 0.3:
                number += 1
                copy, end = tmp_path / str(number), wal(path).stat().st_size if wal(path).exists() else 0
                # A crash after the call, or while it was writing: then it was made completely or not at all.
                log = rng.randint(start, end) if chance < 0.15 else end
                left_behind(path, copy, log)
                state.close()
                state = hurried(SyncState(copy, TARGET))
                model = model if log == end else before
                assert view(state) == model.view(), call
            elif chance < 0.35:
                state.close()
                state = hurried(SyncState(path, TARGET, create=False))
                assert view(state) == model.view()
    finally:
        state.close()


def test_a_process_killed_at_any_moment(path: Path) -> None:
    """One file through several passes, each killed while it writes as fast as it can."""
    rng = random.Random(7)  # noqa: S311
    model = Model()
    for _ in range(6):
        allowed = model.copy()
        calls = [call for call in calls_of(rng, model.copy(), 600) if outcome(allowed, call)]
        with child(path, calls, hurried=True) as process:
            assert line(process) == "open"
            read = rng.randrange(len(calls) // 2)
            assert [line(process) for _ in range(read)] == ["done"] * read
            time.sleep(rng.random() / 500)
            process.kill()
            process.wait()
            finished = read + len(answered(process))
        assert finished < len(calls)
        for call in calls[:finished]:
            outcome(model, call)
        following = model.copy()  # the call that was not answered is made completely or not at all
        outcome(following, calls[finished])
        with SyncState(path, TARGET) as state:
            found = view(state)
        assert found in (model.view(), following.view())
        model = model if found == model.view() else following
    assert len(model.held) > 1
