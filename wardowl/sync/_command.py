"""`wardowl sync`: one pass that brings the store of `wardowl mcp` in line with Confluence and Jira.

It reads the same file: `[store]`, `[embedding]` and `[atlassian]` mean what they mean there. `[sync]` says what to
copy and where the state file is. The schedule is the system's: cron, a CronJob, a timer.
"""

from __future__ import annotations

import base64
import logging
import os
import random
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wardowl._config import ConfigError, Settings, Table
from wardowl.authz import AuthorizationError
from wardowl.sync import Access, AccessLevels
from wardowl.sync._pass import Content, Levels, Report, Source, Store, run
from wardowl.sync._sources import ConfluenceSource, JiraSource
from wardowl.sync._state import StateError, SyncState
from wardowl.sync.confluence import ConfluenceACL
from wardowl.sync.jira import JiraACL
from wardowl.types import Document

__all__ = ["Job", "build"]

_log = logging.getLogger("wardowl")

_PAUSES = (1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 60.0)  # seconds, at most, before a request is sent again
_TEXTS = 64  # in one request to the embedding service

Embeddings = Callable[[Sequence[str]], list[list[float]]]


def patiently(ask: Callable[[], tuple[int, Any]]) -> tuple[int, Any]:
    """Send a request again, later and later, while the service does not answer or says it is asked too often."""
    for pause in _PAUSES:
        try:
            status, answer = ask()
        except AuthorizationError:  # the HTTP client's word for no answer
            _log.debug("a request had no answer and is sent again", exc_info=True)
        else:
            if status != 429:
                return status, answer
        time.sleep(pause * random.uniform(0.5, 1.0))  # noqa: S311
    return ask()


class _Store:
    """The store's backend, with the texts of a batch embedded together."""

    def __init__(self, backend: Any, embeddings: Embeddings) -> None:
        self.backend = backend
        self.embeddings = embeddings

    def add(self, documents: Iterable[Document]) -> None:
        every = list(documents)
        vectors: list[list[float]] = []
        for start in range(0, len(every), _TEXTS):
            vectors += self.embeddings([d.text for d in every[start : start + _TEXTS]])
        self.backend.add(every, vectors)

    def set_metadata(self, metadata: Mapping[str, Mapping[str, Any]]) -> Collection[str]:
        changed: Collection[str] = self.backend.set_metadata(metadata)
        return changed

    def delete(self, ids: Iterable[str]) -> object:
        return self.backend.delete(ids)


class _NoLonger:
    """A source that an earlier pass copied and the file does not name any more. Nothing of it is there."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.acl = AccessLevels()
        self.absent: list[str] = []

    def listed(self) -> dict[str, str]:
        return {}

    def levels(self, items: Sequence[str]) -> dict[str, Levels]:
        return {item: {"": (Access(),)} for item in items}

    def read(self, items: Sequence[str]) -> dict[str, Content]:
        return {}


# ---- the stores ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Kind:
    """What a pass needs of a store besides its backend."""

    create: Callable[[Any, int, Sequence[str]], None]  # what the backend writes to, unless it exists
    count: Callable[[Any], int]  # its chunks
    place: Callable[[Any], str]  # the same for the same collection, and different for every other one


def _create_qdrant(backend: Any, dimensions: int, fields: Sequence[str]) -> None:
    from wardowl.backends.qdrant import create_collection

    create_collection(
        backend.client,
        backend.collection,
        dimensions,
        keyword_fields=fields,
        metadata_key=backend.metadata_key,
        vector_name=backend.vector_name,
    )


def _create_pgvector(backend: Any, dimensions: int, fields: Sequence[str]) -> None:
    from wardowl.backends.pgvector import create_schema

    create_schema(backend.pool, dimensions, table=backend.table)


def _create_elasticsearch(backend: Any, dimensions: int, fields: Sequence[str]) -> None:
    from wardowl.backends.elasticsearch import create_index

    create_index(backend.client, backend.index, dimensions)


def _create_opensearch(backend: Any, dimensions: int, fields: Sequence[str]) -> None:
    from wardowl.backends.opensearch import create_index

    create_index(backend.client, backend.index, dimensions)


def _rows(backend: Any) -> int:
    from psycopg import sql

    with backend.pool.connection() as conn:
        query = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(backend.table))
        return int(conn.execute(query).fetchone()[0])


def _database(backend: Any) -> str:
    from psycopg.conninfo import conninfo_to_dict

    parts = conninfo_to_dict(backend.pool.conninfo)
    return f"{parts.get('host')}:{parts.get('port')}/{parts.get('dbname')} {backend.table}"


KINDS = {
    # Chroma's collection is opened by name, so it is made before there is a backend: see `_open`.
    "chroma": _Kind(lambda *_: None, lambda b: int(b.collection.count()), lambda b: str(b.collection.name)),
    "elasticsearch": _Kind(
        _create_elasticsearch, lambda b: int(b.client.count(index=b.index)["count"]), lambda b: str(b.index)
    ),
    "opensearch": _Kind(
        _create_opensearch, lambda b: int(b.client.count(index=b.index)["count"]), lambda b: str(b.index)
    ),
    "pgvector": _Kind(_create_pgvector, _rows, _database),
    "qdrant": _Kind(
        _create_qdrant, lambda b: int(b.client.count(b.collection, exact=True).count), lambda b: str(b.collection)
    ),
}


def _open(
    settings: Settings, embed: Any, timeout: float, dimensions: int | None, fields: Sequence[str]
) -> tuple[Any, _Kind, str]:
    """The backend that `wardowl mcp` would search, what a pass needs besides, and its place as one text.

    With `dimensions`, what the backend writes to is made unless it exists.
    """
    from wardowl import cli

    table = settings.table("store")
    name = table.choice("kind", tuple(KINDS))
    address = table.text("url", None) or ""
    if name == "chroma":
        address = os.path.realpath(table.text("path"))
        if dimensions is not None:
            Path(address).mkdir(parents=True, exist_ok=True)
            client = cli._load("chromadb", "chroma").PersistentClient(path=table.text("path"))
            client.get_or_create_collection(
                table.text("collection"), metadata={"hnsw:space": "cosine"}, embedding_function=None
            )
    kind = KINDS[name]
    try:
        backend: Any = cli._STORES[name](table, embed, timeout)
        if dimensions is not None:
            kind.create(backend, dimensions, fields)
    except ConfigError:
        raise
    except Exception as exc:  # a client's message can name hosts, users and keys
        _log.debug("wardowl could not open the store", exc_info=True)
        raise ConfigError(
            f"[store] could not be opened ({type(exc).__name__}); "
            "check its address, its key and the name of what it holds"
        ) from None
    return backend, kind, f"{name} {address.rstrip('/')} {kind.place(backend)}"


# ---- the sources -----------------------------------------------------------------------------------------


def _sources(atlassian: Table, sync: Table, timeout: float) -> list[Source]:
    from wardowl import cli

    site = atlassian.url("site").rstrip("/")
    jira_url = atlassian.url("jira_url", None) or site
    confluence_url = atlassian.url("confluence_url", None) or f"{site}/wiki"
    login = base64.b64encode(f"{atlassian.text('user')}:{atlassian.secret('token')}".encode()).decode()
    levels = {
        "spaces": atlassian.integer("confluence_levels", None),
        "projects": atlassian.integer("jira_levels", None),
    }
    atlassian.skip("organization", "organization_key", "remember")  # how `wardowl mcp` finds people
    atlassian.finish()
    client = cli._Reader((jira_url, confluence_url), f"Basic {login}", timeout, patiently)
    comments = sync.flag("comments", False)
    sources: list[Source] = []
    for key, count in levels.items():
        names = sync.texts(key, ())
        if not names:
            continue
        if count is None:
            product = "confluence_levels" if key == "spaces" else "jira_levels"
            raise atlassian.error(product, f"is missing; [sync] {key} needs it")
        try:
            if key == "spaces":
                reader = ConfluenceACL(client, confluence_url)
                sources.append(ConfluenceSource(reader, AccessLevels(count), names, "confluence", f"{site}/wiki"))
            else:
                jira = JiraACL(client, jira_url)
                sources.append(JiraSource(jira, AccessLevels(count), names, "jira", site, comments=comments))
        except ValueError as exc:
            raise sync.error(key, str(exc)) from None
    if not sources:
        raise sync.error("spaces", "is missing, and so is projects; give at least one")
    if atlassian.integer("confluence_levels", None) == atlassian.integer("jira_levels", None):
        # The fields are named after the count: with one count, each product's readers would be let into the other.
        raise atlassian.error("jira_levels", "must differ from confluence_levels, or nothing tells their chunks apart")
    return sources


# ---- the command -----------------------------------------------------------------------------------------


@dataclass
class Job:
    """What a configuration file asks of one pass."""

    settings: Settings
    sources: list[Source]
    embeddings: Any
    state: Path
    size: int
    timeout: float
    written_with: str  # what the stored chunks depend on besides the items: a change writes all of them again

    def check(self) -> str:
        """Ask each side once and store nothing. Says what a pass would read."""
        try:
            self.embeddings("wardowl check")
        except RuntimeError as exc:
            raise ConfigError(f"[embedding] {exc}") from None
        said = []
        for source in self.sources:
            listed = _listed(source)
            said.append(f"{source.name}: {len(listed)} items" + _absent(source.absent))
        return "; ".join(said)

    def run(self) -> dict[str, Report]:
        """One pass over every source, and the removal of those that the file does not name any more."""
        try:
            dimensions = len(self.embeddings("wardowl check"))
        except RuntimeError as exc:
            raise ConfigError(f"[embedding] {exc}") from None
        fields = [name for source in self.sources for name in source.acl.fields]
        backend, kind, place = _open(self.settings, self.embeddings, self.timeout, dimensions, fields)
        with SyncState(self.state, place) as state:
            return copy(
                self.sources,
                _Store(backend, self.embeddings.many),
                kind.count(backend),
                state,
                size=self.size,
                settings=f"{self.written_with} {dimensions}",
            )


def copy(
    sources: Sequence[Source], store: Store, count: int, state: SyncState, *, size: int, settings: str
) -> dict[str, Report]:
    """One pass over every source and every earlier one. `count` is how many chunks the store holds now."""
    least, most = state.expected()
    if not least <= count <= most:
        raise StateError(
            f"the store holds {'more' if count > most else 'fewer'} chunks than this state file lists. The file may be "
            "an older copy, or something else wrote to the store. Start again with a new collection in [store] and "
            "a new file as [sync] state"
        )
    names = {source.name for source in sources}
    gone = [_NoLonger(name) for name in state.sources() if name not in names]
    return {source.name: run(source, store, state, size=size, settings=settings) for source in [*gone, *sources]}


def _listed(source: Source) -> Mapping[str, str]:
    try:
        return source.listed()
    except Exception as exc:
        _log.debug("wardowl could not list %s", source.name, exc_info=True)
        raise ConfigError(f"[atlassian] {source.name} could not be listed ({type(exc).__name__}: {exc})") from None


def _absent(places: Sequence[str]) -> str:
    return f" (not found, or not shown to this user: {', '.join(places)})" if places else ""


def told(name: str, report: Report) -> str:
    """One line about a pass, with ids and numbers only."""
    counts = {
        "listed": report.listed,
        "unchanged": report.unchanged,
        "written": report.written,
        "with new permissions": report.permissions,
        "removed": report.removed,
        "readable by nobody": report.unreadable,
    }
    line = f"{name}: " + ", ".join(f"{count} {what}" for what, count in counts.items()) + _absent(report.absent)
    if report.narrowed:
        line += (
            f"; under more rules than {name}_levels holds, so stored for fewer people than may read them, until it is "
            f"{max(report.narrowed.values())} or more: {', '.join(report.narrowed)}"
        )
    if report.later:
        line += f"; changed while they were read, left for the next pass: {', '.join(report.later)}"
    if report.failed:
        line += "; failed: " + ", ".join(f"{item} ({why})" for item, why in report.failed.items())
    return line


def build(text: str, environ: Mapping[str, str]) -> Job:
    """What the file describes, or a `ConfigError` that says what to change. Nothing is asked yet."""
    from wardowl import cli

    settings = Settings(text, environ, cli.TABLES)
    sync = settings.table("sync")
    timeout = sync.seconds("timeout", 30.0)
    sources = _sources(settings.table("atlassian"), sync, timeout)
    state = Path(sync.text("state"))
    size = sync.integer("chunk_size", 1200, least=200)
    sync.finish()
    embedding = settings.table("embedding")
    model = embedding.text("model")
    return Job(
        settings=settings,
        sources=sources,
        embeddings=cli._embedding(embedding, timeout, patiently),
        state=state,
        size=size,
        timeout=timeout,
        written_with=model,
    )
