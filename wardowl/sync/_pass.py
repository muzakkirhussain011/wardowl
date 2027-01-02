"""One pass over a source: its items, with the permissions each had while it had the stored text.

An item is a page or an issue. Its text and its permissions come from several answers, and both can change
between two of them. What is stored together must have been true together at one moment, or a text could
become readable for somebody who never could read it. So the permissions are read before the text and once
more after it. Equal answers on both sides held in between, when the text was read. Otherwise the item is read again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from wardowl.sync import Access, AccessLevels, _distinct
from wardowl.sync._state import Item, StateError, SyncState
from wardowl.sync._text import Block, split
from wardowl.types import Document

__all__ = ["Content", "Report", "Source", "Store", "run"]

_TRIES = 3  # readings of one item whose permissions or text change meanwhile
_IN_A_ROW = 5  # items that fail one after another before the pass gives up: the service is down, not the items

Levels = Mapping[str, tuple[Access, ...]]


@dataclass(frozen=True)
class Content:
    """An item's own text, from one answer. A part is the text itself (`""`) or a comment with readers of its own."""

    version: str
    title: str
    url: str
    parts: Mapping[str, Sequence[Block]]
    left_out: int = 0


class Source(Protocol):
    """Where the items come from. Every method asks the service when it is called, and keeps nothing."""

    name: str
    acl: AccessLevels
    absent: list[str]  # the places that the last list did not find, or that these credentials cannot see

    def listed(self) -> Mapping[str, str]:
        """Every item in the places to be read, with its version. An incomplete list must raise.

        The version is `""` where the text can change without a new one.
        """

    def levels(self, items: Sequence[str]) -> Mapping[str, Levels]:
        """Who may read each part of each item. An item that is gone is left out, or readable by nobody."""

    def read(self, items: Sequence[str]) -> Mapping[str, Content]:
        """The text of each item. One that is gone, or in another place, is left out.

        It is asked of the item itself. A list can show the text of a moment before, with the permissions of now.
        """


class Store(Protocol):
    """What a pass needs of a backend. A call returns after the store has confirmed it, and raises otherwise."""

    def add(self, documents: Iterable[Document]) -> None: ...
    def set_metadata(self, metadata: Mapping[str, Mapping[str, Any]]) -> Collection[str]: ...
    def delete(self, ids: Iterable[str]) -> object: ...


@dataclass
class Report:
    """What a pass did, in numbers of items. It is complete when nothing failed and nothing was left for later."""

    listed: int = 0
    unchanged: int = 0
    written: int = 0  # text and permissions
    permissions: int = 0  # the permissions alone
    removed: int = 0
    unreadable: int = 0  # by anybody, as far as the source told these credentials: not stored
    left_out: int = 0  # parts of the texts written in this pass
    narrowed: dict[str, int] = field(default_factory=dict)
    """Items under more rules than the source's `acl` holds, and how many they need. They are stored for fewer people
    than may read them."""
    later: list[str] = field(default_factory=list)  # changed during each reading: they keep what was stored before
    failed: dict[str, str] = field(default_factory=dict)  # the item and the kind of error
    absent: list[str] = field(default_factory=list)  # spaces or projects that are not there

    @property
    def complete(self) -> bool:
        return not (self.later or self.failed or self.absent)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _nobody(levels: Levels | None) -> bool:
    """True when no reader can pass: the item is gone, or one of its levels names nobody."""
    own = (levels or {}).get("")
    return not own or any(not (level.users or level.groups or level.everyone) for level in own)


class _Pass:
    def __init__(self, source: Source, store: Store, state: SyncState, size: int, batch: int, settings: str) -> None:
        self.source, self.store, self.state = source, store, state
        self.size, self.batch, self.settings = size, batch, settings
        self.report = Report()
        self.failures = 0  # one after another

    # ---- what is known about an item -----------------------------------------------------------------

    def readers(self, levels: Levels) -> str:
        """A digest of the permissions as they are stored."""
        return _digest({part: self.source.acl.with_access({}, own) for part, own in levels.items()})

    def fits(self, item: str, levels: Levels) -> None:
        needs = max(len(_distinct(own)) for own in levels.values())
        if needs > self.source.acl.count:
            self.report.narrowed[item] = needs

    def text(self, content: Content) -> str:
        """A digest of everything else in the chunks. A change of the settings changes it too."""
        parts = {part: [[b.text, b.heading] for b in blocks] for part, blocks in content.parts.items()}
        return self.prefix() + _digest([content.title, content.url, parts])

    def prefix(self) -> str:
        return _digest([self.settings, self.size])[:16] + ":"

    # ---- the steps -----------------------------------------------------------------------------------

    def run(self) -> Report:
        name = self.source.name
        listed = self.source.listed()  # raises unless it is complete: nothing is removed after half a list
        known = self.state.items(name)
        unfinished = set(self.state.unfinished(name))
        self.report.listed, self.report.absent = len(listed), list(self.source.absent)
        # What the list does not show may still be there: a list can be older than the item. So the item is asked.
        unlisted = [item for item in [*known, *sorted(unfinished)] if item not in listed]
        for items in self.batches(unlisted):
            self.careful(items, self.missing)
        changed: list[str] = []
        for items in self.batches(listed):
            self.careful(items, lambda some: changed.extend(self.compare(some, listed, known)))
        for items in self.batches(changed):  # after every change of permissions alone, which are quick
            self.careful(items, self.update)
        return self.report

    def batches(self, items: Iterable[str]) -> Iterator[list[str]]:
        every = list(items)
        for start in range(0, len(every), self.batch):
            yield every[start : start + self.batch]

    def careful(self, items: list[str], step: Any) -> None:
        """Take the step for all items at once. After an error take it for each alone, so that one cannot stop all."""
        try:
            step(items)
        except StateError:
            raise
        except Exception as exc:
            if len(items) > 1:
                for item in items:
                    self.careful([item], step)
                return
            self.report.failed[items[0]] = type(exc).__name__
            self.failures += 1
            if self.failures >= _IN_A_ROW:
                raise
        else:
            self.failures = 0

    def missing(self, items: list[str]) -> None:
        there = self.source.read(items)
        for item in items:
            if item not in there:
                self.remove(item)
        self.update([item for item in items if item in there])

    def compare(self, items: list[str], listed: Mapping[str, str], known: Mapping[str, Item]) -> list[str]:
        """Settle the items whose text is as it was, and return the others."""
        levels = self.source.levels(items)
        rest: list[str] = []
        quick: list[str] = []
        unsure: dict[str, Levels] = {}  # the text has to be looked at
        for item in items:
            before, now, version = known.get(item), levels.get(item), listed[item]
            if before is None or version not in ("", before.version) or not before.digest.startswith(self.prefix()):
                rest.append(item)
            elif now is None or _nobody(now) or not before.digest.endswith(":" + self.readers(now)):
                quick.append(item)
            elif version:
                self.report.unchanged += 1
                self.fits(item, now)
            else:
                unsure[item] = now
        self.update(quick)
        there = self.source.read(list(unsure)) if unsure else {}
        for item, now in unsure.items():
            if item in there and known[item].digest == f"{self.text(there[item])}:{self.readers(now)}":
                self.report.unchanged += 1
                self.fits(item, now)
            else:
                rest.append(item)
        return rest

    def remove(self, item: str) -> None:
        ids = self.state.chunks(self.source.name, item)
        self.state.plan(self.source.name, item, ())
        if ids:
            self.store.delete(sorted(ids))
        self.state.forgotten(self.source.name, item)
        self.report.removed += 1

    def update(self, items: list[str]) -> None:
        """Read the items until their text and permissions belong together, and store them."""
        for _ in range(_TRIES):
            if not items:
                return
            before = self.source.levels(items)
            contents = self.source.read(items)
            after = self.source.levels(items)
            again: list[str] = []
            for item in items:
                content, levels = contents.get(item), after.get(item)
                if content is None:
                    self.gone(item)
                elif before.get(item) != levels or (levels and levels.keys() != content.parts.keys()):
                    again.append(item)  # the second: a comment that only one of the answers has
                elif levels is None or _nobody(levels):
                    self.report.unreadable += 1
                    self.gone(item)
                else:
                    self.write(item, content, levels)
            items = again
        self.report.later += items

    def gone(self, item: str) -> None:
        name = self.source.name
        if self.state.item(name, item) is not None or self.state.chunks(name, item) or item in self.pending():
            self.remove(item)

    def pending(self) -> set[str]:
        return set(self.state.unfinished(self.source.name))

    def chunks(self, item: str, content: Content, levels: Levels) -> Iterator[Document]:
        fields = {"title": content.title, "url": content.url, "source": self.source.name}
        for part, blocks in content.parts.items():
            metadata = self.source.acl.with_access(fields, levels[part])
            for n, text in enumerate(split(content.title, blocks, self.size)):
                yield Document("/".join([self.source.name, item, *([part] if part else []), str(n)]), text, metadata)

    def write(self, item: str, content: Content, levels: Levels) -> None:
        name, state = self.source.name, self.state
        self.fits(item, levels)
        documents = list(self.chunks(item, content, levels))
        ids = {d.id for d in documents}
        text = self.text(content)
        digest = f"{text}:{self.readers(levels)}"
        stored = state.item(name, item)
        if stored is not None and stored.digest == digest:  # the version alone is new
            state.stored(name, item, content.version, digest, ids)
            self.report.unchanged += 1
            return
        same = stored is not None and stored.digest.startswith(text + ":") and state.chunks(name, item) == ids
        state.plan(name, item, ids)
        if same and set(self.store.set_metadata({d.id: d.metadata for d in documents})) == ids:
            self.report.permissions += 1
        else:
            if documents:
                self.store.add(documents)
            self.report.written += 1
            self.report.left_out += content.left_out
        left = state.chunks(name, item) - ids
        if left:
            self.store.delete(sorted(left))
        state.stored(name, item, content.version, digest, ids)


def run(
    source: Source, store: Store, state: SyncState, *, size: int = 1200, batch: int = 50, settings: str = ""
) -> Report:
    """Bring `store` in line with `source` once. What was not finished in an earlier pass is done again.

    `settings` names whatever else the stored chunks depend on, such as the embedding model: when it changes,
    every item is written again. An error about one item is in the report, and the item keeps what was stored
    before. An error about the list, the state file or several items in a row ends the pass.
    """
    return _Pass(source, store, state, size, batch, settings).run()
