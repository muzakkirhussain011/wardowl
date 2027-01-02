"""The state file of `wardowl sync`: which chunks the store may hold, and what each item last looked like.

Stores cannot list their chunks, so this file is the only record of them. An id is written here before its
chunk goes to the store, and taken out after the store has deleted it. So after a crash at any moment the file
may list chunks that the store does not have, but never misses one that it has::

    with SyncState("sync.state", "the store and its collection") as state:
        state.plan(source, page, ids)  # before the first write, also when only the permissions changed
        ...  # write the chunks; delete state.chunks(source, page) - ids
        state.stored(source, page, version, digest, ids)

        state.plan(source, gone, ())  # before the first deletion
        ...  # delete state.chunks(source, gone)
        state.forgotten(source, gone)

The file holds ids, versions and digests: no titles, no texts, no people. It is an SQLite database. While a pass
runs, and after a crash, a second file with the same name and `-wal` belongs to it: move or copy both or neither.
An older copy does not know what was stored since, and this module cannot tell: never put one back.
"""

from __future__ import annotations

import hashlib
import os
import random
import sqlite3
import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self

__all__ = ["Item", "StateError", "SyncState"]

_APPLICATION = 0x574F574C  # in the header of every state file, to tell it from other SQLite databases
_FORMAT = 1
_TABLES = (
    "CREATE TABLE state (target TEXT NOT NULL, used INTEGER NOT NULL)",
    # An item without a version is unfinished.
    "CREATE TABLE items (key INTEGER PRIMARY KEY, source TEXT NOT NULL, item TEXT NOT NULL,"
    " version TEXT, digest TEXT, UNIQUE (source, item))",
    "CREATE TABLE chunks (id TEXT PRIMARY KEY, item INTEGER NOT NULL) WITHOUT ROWID",
    "CREATE INDEX chunks_by_item ON chunks (item)",
    f"PRAGMA application_id = {_APPLICATION}",
    f"PRAGMA user_version = {_FORMAT}",
)
_PAUSES = (0.02, 0.04, 0.08)  # seconds, at most, between the attempts to get the lock


class StateError(Exception):
    """The state file cannot be used, or not in this way. The message names no path, id or target."""


@dataclass(frozen=True)
class Item:
    """The version and the digest that an item had when it was last stored completely."""

    version: str
    digest: str


class SyncState:
    """One state file, open for one pass over one `target`: the store and the collection that it belongs to.

    As long as it is open, every other attempt to open the file fails, from this process or another one. The
    system ends the lock with the process, so a crash leaves none behind. It is as good as the locks of the file
    system: use a local disk or a volume, not a network share without locks.

    A missing file is created, readable by its owner only where the system knows such rights, or refused with
    `create=False`. A file that belongs to another target, that a newer wardowl wrote, or that is no state file is
    refused and stays as it is. `target` is kept as a digest. Leave out of it what may change, such as a password.

    Each change is on the disk when its method returns, also if the power fails then. Whatever goes wrong with the
    file raises `StateError`: do not go on as if the change was made. Use the object in the thread that opened it.
    """

    def __init__(self, path: str | os.PathLike[str], target: str, *, create: bool = True) -> None:
        name = os.path.realpath(path)
        if create:
            try:
                # Not left to SQLite, which would let others read the file. Nor is a file that exists opened here:
                # on POSIX systems, closing it would end the lock that another thread holds on it.
                os.close(os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
            except FileExistsError:
                pass
            except OSError as exc:
                raise StateError(f"the state file cannot be created: {exc.strerror}") from None
        elif not os.path.exists(name):
            raise StateError("there is no state file at this path")
        with _explained():
            self._db = _open(name, hashlib.sha256(target.encode()).hexdigest(), create)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the file and end the lock. Closing again does nothing."""
        with _explained():
            self._db.close()

    @property
    def new(self) -> bool:
        """True until the first chunk id is planned, however often the file is opened before that.

        Chunks that a store holds while this is True are not from this file: the store was filled by something
        else, or its state file is lost. Refuse it.
        """
        return not self._rows("SELECT used FROM state")[0][0]

    def sources(self) -> list[str]:
        """Every source with an item here: also one that is no longer asked for, whose chunks are still stored."""
        return [source for (source,) in self._rows("SELECT DISTINCT source FROM items ORDER BY source")]

    def item(self, source: str, item_id: str) -> Item | None:
        """What was last stored completely, or None when the item is unknown or unfinished."""
        rows = self._rows(
            "SELECT version, digest FROM items WHERE source = ? AND item = ? AND version IS NOT NULL", source, item_id
        )
        return Item(*rows[0]) if rows else None

    def items(self, source: str) -> dict[str, Item]:
        """The items that are stored completely. Together with `unfinished` these are all items of the source."""
        rows = self._rows("SELECT item, version, digest FROM items WHERE source = ? AND version IS NOT NULL", source)
        return {item_id: Item(version, digest) for item_id, version, digest in rows}

    def unfinished(self, source: str) -> list[str]:
        """The items whose chunks were being written or deleted when a pass ended: the store may hold any part."""
        rows = self._rows("SELECT item FROM items WHERE source = ? AND version IS NULL ORDER BY item", source)
        return [item_id for (item_id,) in rows]

    def chunks(self, source: str, item_id: str) -> frozenset[str]:
        """Every chunk id that the store may hold for this item, also from writes that were not finished."""
        rows = self._rows(
            "SELECT id FROM chunks WHERE item = (SELECT key FROM items WHERE source = ? AND item = ?)", source, item_id
        )
        return frozenset(chunk_id for (chunk_id,) in rows)

    def expected(self) -> tuple[int, int]:
        """The fewest and the most chunks that the store can hold between two passes.

        More than that are not from this file, which may be an older copy. With fewer, something else deleted some.
        """
        (every, sure), *_ = self._rows(
            "SELECT count(*), count(version) FROM chunks LEFT JOIN items ON items.key = chunks.item"
        )
        return sure, every

    def plan(self, source: str, item_id: str, ids: Collection[str]) -> None:
        """List `ids` for the item next to those it has, and count it as unfinished from here on.

        Call it before anything of the item changes in the store: new chunks, new permissions on the same
        chunks, or, without ids, a deletion. An id that another item has is an error.
        """
        planned = _checked(ids)
        with self._change():
            found = self._find(source, item_id)
            if found is None:
                key = self._db.execute("INSERT INTO items (source, item) VALUES (?, ?)", (source, item_id)).lastrowid
            else:
                key = found[0]
                self._db.execute("UPDATE items SET version = NULL, digest = NULL WHERE key = ?", (key,))
            try:
                self._db.executemany(
                    "INSERT INTO chunks (id, item) VALUES (?, ?)", [(i, key) for i in planned - self._listed(key)]
                )
            except sqlite3.IntegrityError:
                raise StateError("a chunk id belongs to another item already: ids must not repeat") from None
            if planned:
                self._db.execute("UPDATE state SET used = 1 WHERE used = 0")

    def stored(self, source: str, item_id: str, version: str, digest: str, ids: Collection[str]) -> None:
        """Record that the store holds exactly `ids` for the item, as `version` and `digest` describe it.

        Call it after the store has confirmed the writes and the deletion of every other id in `chunks`. Without
        `plan` before it, only the version may differ from what is recorded: nothing changed in the store then.
        """
        if not isinstance(version, str) or not isinstance(digest, str):
            raise TypeError("version and digest must be strings")
        left = _checked(ids)
        with self._change():
            key, unfinished, before = self._find(source, item_id) or (None, False, None)
            listed = self._listed(key)
            if key is None or not left <= listed or not (unfinished or (left == listed and digest == before)):
                raise _unplanned()
            self._db.executemany("DELETE FROM chunks WHERE id = ?", [(i,) for i in listed - left])
            self._db.execute("UPDATE items SET version = ?, digest = ? WHERE key = ?", (version, digest, key))

    def forgotten(self, source: str, item_id: str) -> None:
        """Take the item and its ids out. Call it after `plan`, and after the store has deleted all its chunks."""
        with self._change():
            key, unfinished, _ = self._find(source, item_id) or (None, False, None)
            if not unfinished:
                raise _unplanned()
            self._db.execute("DELETE FROM chunks WHERE item = ?", (key,))
            self._db.execute("DELETE FROM items WHERE key = ?", (key,))

    def _rows(self, query: str, *values: str) -> list[Any]:
        with _explained():
            return self._db.execute(query, values).fetchall()

    def _find(self, source: str, item_id: str) -> tuple[int, bool, str | None] | None:
        row: tuple[int, bool, str | None] | None = self._db.execute(
            "SELECT key, version IS NULL, digest FROM items WHERE source = ? AND item = ?", (source, item_id)
        ).fetchone()
        return row

    def _listed(self, key: int | None) -> set[str]:
        return {chunk_id for (chunk_id,) in self._db.execute("SELECT id FROM chunks WHERE item = ?", (key,))}

    @contextmanager
    def _change(self) -> Iterator[None]:
        with _explained(), _transaction(self._db):
            yield


def _checked(ids: Collection[str]) -> set[str]:
    if isinstance(ids, str):
        # set("page") would be {"p", "a", "g", "e"}: reject instead of listing ids that no chunk has.
        raise TypeError("ids must be a collection of ids, not a single string")
    found = set(ids)
    if not all(isinstance(i, str) for i in found):
        raise TypeError("ids must be strings")
    return found


def _unplanned() -> StateError:
    return StateError("the item was not planned like this: call plan before changing its chunks in the store")


def _open(name: str, target: str, create: bool) -> sqlite3.Connection:
    """Open and lock the file. Two that try at the same moment can each find it taken by the other. So whoever is
    refused lets go of it and tries again a little later, and one of them gets it."""
    for pause in _PAUSES:
        try:
            return _open_once(name, target, create)
        except sqlite3.OperationalError as exc:
            if _code(exc) != sqlite3.SQLITE_BUSY:
                raise
        time.sleep(pause * random.random())  # noqa: S311
    return _open_once(name, target, create)


def _open_once(name: str, target: str, create: bool) -> sqlite3.Connection:
    db = sqlite3.connect(name, timeout=0, isolation_level=None)
    try:
        db.execute("PRAGMA locking_mode = EXCLUSIVE")  # from the first transaction until the connection is closed
        with _transaction(db):
            if os.path.getsize(name):
                _check(db, target)
            elif create:  # also after a crash while the file was created
                for statement in _TABLES:
                    db.execute(statement)
                db.execute("INSERT INTO state (target, used) VALUES (?, 0)", (target,))
            else:
                raise StateError("the state file is empty: it was never used, or its content is lost")
        # One write to the disk per change, where a rollback journal needs several. Only now: the setting is kept
        # in the file, and a file that is refused must not change.
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = FULL")
        db.execute("PRAGMA fullfsync = ON")  # macOS: otherwise a change may stay in the memory of the disk
    except BaseException:
        db.close()
        raise
    return db


def _check(db: sqlite3.Connection, target: str) -> None:
    if db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION:
        raise _foreign()
    if db.execute("PRAGMA user_version").fetchone()[0] > _FORMAT:
        raise StateError("a newer version of wardowl wrote the state file: update wardowl")
    if db.execute("SELECT target FROM state").fetchone()[0] != target:
        raise StateError("the state file belongs to another store or collection: give each one a file of its own")


def _foreign() -> StateError:
    return StateError("the file is not a state file of wardowl sync: name another path")


@contextmanager
def _transaction(db: sqlite3.Connection) -> Iterator[None]:
    db.execute("BEGIN EXCLUSIVE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def _code(error: sqlite3.Error) -> int:
    return getattr(error, "sqlite_errorcode", 0) & 0xFF  # the rest of the number only says more about the same


@contextmanager
def _explained() -> Iterator[None]:
    """SQLite's errors as `StateError`. Their texts name tables and columns of this module, and no values."""
    try:
        yield
    except UnicodeEncodeError:
        raise StateError("an id, a version or a digest holds characters that are not valid text") from None
    except sqlite3.Error as exc:
        code = _code(exc)
        if code == sqlite3.SQLITE_BUSY:
            raise StateError("the state file is in use by another pass: wait until that one has ended") from None
        if code == sqlite3.SQLITE_NOTADB:
            raise _foreign() from None
        if code == sqlite3.SQLITE_CORRUPT:
            raise StateError("the state file is damaged: start again with a new collection and a new file") from None
        raise StateError(f"the state file cannot be used: {exc}") from None
