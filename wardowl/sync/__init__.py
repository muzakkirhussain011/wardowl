"""Copying permissions from where documents live onto their chunks.

A source system such as Google Drive knows who may read each document. `Access` holds that answer
in the form `MetadataACLAuthorizer` reads: user ids, group names, and whether everyone may read.
A connector in this package reads it from a source, `with_access` writes it into a chunk's
metadata, and the backend's `set_metadata` stores it without embedding the chunk again::

    access = drive.access(file_id)
    backend.set_metadata({cid: with_access(metadata, access) for cid, metadata in chunks.items()})

Connectors fail closed: a grant they cannot read, or one that does not let its holder read the
document's content, grants nothing. When an answer holds grants that end on their own,
`Access.expires_at` is the earliest of those ends, and `with_access` writes it to the chunks:
sync the document again by then, since `MetadataACLAuthorizer` does not read it.

Some sources ask more than one question of a reader: in Confluence, may they view the space, and
does every restricted page above this one let them in? Each answer is an `Access`, and one pair of
fields cannot hold several, since who is in a group is known only when the user signs in.
`AccessLevels` stores each answer in fields of its own and gives the authorizer that requires all
of them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from wardowl.authz import AllOf, MetadataACLAuthorizer

__all__ = ["Access", "AccessLevels", "with_access"]


def _names(kind: str, names: Iterable[str]) -> frozenset[str]:
    if isinstance(names, str):
        # frozenset("eng") would be {"e", "n", "g"}: reject instead of guessing.
        raise TypeError(f"{kind} must be a collection of names, not a single string")
    items = frozenset(names)
    if not all(isinstance(n, str) and n for n in items):
        raise ValueError(f"{kind} must be non-empty strings")
    return items


@dataclass(frozen=True)
class Access:
    """Who may read a document: these users, the members of these groups, or everyone.

    `Access()` grants nobody: the safe answer when a source says nothing. `expires_at`, a
    timezone-aware time, is when the earliest grant in the answer ends: from then on the answer
    may grant more than the source does, so the document must be synced again before it.
    """

    users: frozenset[str] = frozenset()
    groups: frozenset[str] = frozenset()
    everyone: bool = False
    expires_at: datetime | None = None

    def __init__(
        self,
        users: Iterable[str] = (),
        groups: Iterable[str] = (),
        everyone: bool = False,
        expires_at: datetime | None = None,
    ) -> None:
        if not isinstance(everyone, bool):
            raise TypeError("everyone must be True or False")
        if expires_at is not None and (not isinstance(expires_at, datetime) or expires_at.utcoffset() is None):
            raise TypeError("expires_at must be a timezone-aware datetime, or None")
        object.__setattr__(self, "users", _names("users", users))
        object.__setattr__(self, "groups", _names("groups", groups))
        object.__setattr__(self, "everyone", everyone)
        object.__setattr__(self, "expires_at", expires_at)

    def metadata(
        self,
        *,
        users_field: str = "allowed_users",
        groups_field: str = "allowed_groups",
        everyone: str = "*",
        expires_field: str = "access_expires_at",
    ) -> dict[str, Any]:
        """The permission fields for `MetadataACLAuthorizer`, with its default field names and marker.

        Both fields are always present, so writing them replaces every earlier grant. A group
        named like the `everyone` marker raises `ValueError`: stored, it would let everyone read.
        When `expires_at` is set, `expires_field` holds it too, in UTC to the second, rounded down
        (`"2026-10-17T12:00:00Z"`), so stored expiries sort as text.
        """
        if everyone in self.groups:
            raise ValueError(f"a group named {everyone!r} would read as everyone")
        groups = (self.groups | {everyone}) if self.everyone else self.groups
        fields: dict[str, Any] = {users_field: sorted(self.users), groups_field: sorted(groups)}
        if self.expires_at is not None:
            fields[expires_field] = self.expires_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return fields


def with_access(
    metadata: Mapping[str, Any],
    access: Access,
    *,
    users_field: str = "allowed_users",
    groups_field: str = "allowed_groups",
    everyone: str = "*",
    expires_field: str = "access_expires_at",
) -> dict[str, Any]:
    """A chunk's metadata with its permission fields replaced by `access`, and every other key kept.

    An expiry written by an earlier sync is removed when `access` has none.
    """
    kept = {key: value for key, value in metadata.items() if key != expires_field}
    fields = access.metadata(
        users_field=users_field, groups_field=groups_field, everyone=everyone, expires_field=expires_field
    )
    return {**kept, **fields}


def _covers(wide: Access, narrow: Access) -> bool:
    """True when everyone `narrow` names is named by `wide`: `wide` then adds nothing to `narrow`."""
    return narrow.users <= wide.users and narrow.groups <= wide.groups


def _both(a: Access, b: Access) -> Access:
    """The users and groups named by both: whoever matches this one matches each of them."""
    return Access(a.users & b.users, a.groups & b.groups)


def _distinct(levels: Iterable[Access]) -> list[Access]:
    """The fewest of `levels` found to allow exactly the same readers, whatever the groups hold."""
    kept: list[Access] = []
    people: Access | None = None  # levels that name only users: their intersection is exact
    for level in levels:
        if level.everyone:
            continue
        if level.groups:
            kept.append(level)
        else:
            people = level if people is None else _both(people, level)
    if people is not None:
        kept.append(people)
    found: list[Access] = []
    for i, level in enumerate(kept):
        # Of two equal levels the first stays; a level that another one narrows goes.
        if not any(_covers(level, o) and (not _covers(o, level) or j < i) for j, o in enumerate(kept) if j != i):
            found.append(level)
    return found


def _fit(levels: Iterable[Access], count: int) -> list[Access]:
    """At most `count` levels that let in nobody whom `levels` keeps out."""
    found = _distinct(levels)
    while len(found) > count:
        pairs = [(i, j) for j in range(len(found)) for i in range(j)]
        merged = {(i, j): _both(found[i], found[j]) for i, j in pairs}
        i, j = max(pairs, key=lambda p: len(merged[p].users) + len(merged[p].groups))
        found = _distinct([*(x for n, x in enumerate(found) if n not in (i, j)), merged[i, j]])
    return found


class AccessLevels:
    """Several `Access` rules on one chunk, each of which must allow the reader.

    Use the same object, or one built with the same arguments, to write the chunks and to read them::

        acl = AccessLevels(3)
        backend.set_metadata({cid: acl.with_access(metadata, levels) for cid, metadata in chunks.items()})
        retriever = PermissionedRetriever(backend, acl.authorizer())

    Level 1 of 3 is stored in `allowed_users_1of3` and `allowed_groups_1of3`, and so on. A chunk
    with fewer levels than `count` holds the `everyone` marker in the rest. The number of levels is
    part of the names, so chunks written with another `count` are readable by nobody until they are
    synced again, rather than readable with one level left out. The plain `allowed_users` and
    `allowed_groups` are written empty, so a plain `MetadataACLAuthorizer` refuses these chunks
    instead of reading one level of several, and
    `AnyOf(MetadataACLAuthorizer(), acl.authorizer())` serves them next to chunks that have one.

    Levels that change nothing are left out first: a level that allows everyone, one that names
    everybody another level names, and all but one of the levels that name only users. When more
    than `count` remain, the ones with the most names in common are merged into the names they
    share. That never lets in a reader whom a level keeps out, but it can keep out one whom every
    level lets in, through a different name in each: `fits` says whether that can happen.
    """

    def __init__(
        self,
        count: int = 3,
        *,
        users_field: str = "allowed_users",
        groups_field: str = "allowed_groups",
        everyone: str = "*",
        expires_field: str = "access_expires_at",
        actions: Sequence[str] = ("read",),
    ) -> None:
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("count must be a whole number, 1 or more")
        if not isinstance(everyone, str) or not everyone.strip():
            raise ValueError("everyone must be a name, not blank: unused levels hold it")
        if users_field == groups_field:
            raise ValueError("users_field and groups_field must differ")
        self.count = count
        self.users_field = users_field
        self.groups_field = groups_field
        self.everyone = everyone
        self.expires_field = expires_field
        self.actions = tuple(actions)
        self._levels = tuple(
            (f"{users_field}_{n}of{count}", f"{groups_field}_{n}of{count}") for n in range(1, count + 1)
        )
        self._level_field = re.compile(f"(?:{re.escape(users_field)}|{re.escape(groups_field)})_[0-9]+of[0-9]+")

    @property
    def fields(self) -> tuple[str, ...]:
        """The names of the fields the authorizer reads, for stores that index fields by name."""
        return tuple(name for pair in self._levels for name in pair)

    def fits(self, levels: Iterable[Access]) -> bool:
        """False when `levels` need more than `count`, so storing them can keep out some of their readers."""
        return len(_distinct(levels)) <= self.count

    def with_access(self, metadata: Mapping[str, Any], levels: Iterable[Access]) -> dict[str, Any]:
        """A chunk's metadata with its permission fields replaced by `levels`, and every other key kept.

        Fields written with another `count` are removed. The expiry written is the earliest among the
        levels. No levels at all raises `ValueError`: it would let everyone read.
        """
        if isinstance(levels, Access):
            raise TypeError("levels must be a collection of Access, not a single one")
        given = list(levels)
        if not given:
            raise ValueError("no levels given: pass Access() for nobody, or Access(everyone=True) for everyone")
        ends = [level.expires_at for level in given if level.expires_at is not None]
        plain = Access(expires_at=min(ends) if ends else None)
        kept = {key: value for key, value in metadata.items() if not self._level_field.fullmatch(key)}
        fields = with_access(
            kept,
            plain,
            users_field=self.users_field,
            groups_field=self.groups_field,
            everyone=self.everyone,
            expires_field=self.expires_field,
        )
        stored = _fit(given, self.count)
        stored += [Access(everyone=True)] * (self.count - len(stored))
        for level, (users_field, groups_field) in zip(stored, self._levels, strict=True):
            fields |= Access(level.users, level.groups, level.everyone).metadata(
                users_field=users_field, groups_field=groups_field, everyone=self.everyone
            )
        return fields

    def authorizer(self) -> AllOf:
        """The authorizer that requires every level. It has an exact filter, so searches pre-filter."""
        return AllOf(
            *(
                MetadataACLAuthorizer(
                    users_field=users_field, groups_field=groups_field, everyone=self.everyone, actions=self.actions
                )
                for users_field, groups_field in self._levels
            )
        )
