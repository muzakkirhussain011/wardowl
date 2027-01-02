"""A model of Confluence Cloud, Jira Cloud and a vector store, to judge a sync that copies text with its permissions.

`run_scenario(sync_pass, seed)` runs a sync several times against a small site that changes between the
passes and in the middle of them, and checks criteria 1 to 4 of the sync command's design. `at_every_step`
stops a pass, or makes it fail, at each of its requests and writes in turn.

`FakeSite` holds the facts and answers two ways. `rule` and `may_read` decide from the facts who may read an
item. `answer` serves the same facts in the shapes Atlassian documents, which is all a sync sees. Nothing
here calls the library: from `wardowl` come only the classes that the stores' interface is made of.

Who may read is never compared by name. A rule is a table with one bit for every person there could be:
each account, with each set of groups. Two rules are the same exactly if they let in the same people
whoever joins or leaves a group later.

Where the rules come from ("help" is support.atlassian.com, "API" the descriptions of the REST APIs):

* A page is read by whoever may view its space and passes every view restriction on it and above it (help:
  "Change who can find content and what they can do with it"). A restriction on editing keeps nobody from
  reading. An entry that lets its holder edit lets it view, and entries count only while viewing is
  restricted (API: `ContentRestrictionState`).
* A Smart Link in the tree has no restriction of its own and hands on what is above it (help: "Get started with
  Smart Links in the content tree"; the API has no restrictions for the kind `embed`).
* A space is viewed through permissions, through roles, or through both while a site moves from one to the
  other (API: `GET /space-role-mode`). A role counts when it holds `read/space`.
* Archiving takes an item out of the tree, so it loses what it inherited and keeps its own restriction. Items
  left behind move up. Archived together, a branch keeps its order (help: "Archive content items").
* Deleting moves the children up, and restoring puts the item at the root of its space without what it
  inherited (help: "Delete, restore, or purge a content item").
* An issue is read by whoever may browse its project and, when it has a security level, is a member of that
  level (API: `GET /issue/{id}`). A comment with a visibility needs that group or role too (API: `GET
  /issue/{id}/comment`). An issue that moves gets the default level of its new project (help: "What are work
  item security schemes?").
* An account that may not see something is told 404, as if it did not exist, and lists leave it out (API).

What Atlassian does not say, or what the design still has to ask the live site, is a field of `Options`.
Left at None it differs from seed to seed, so that a sync cannot rely on it.

Permissions take several requests to read, and no answer says at which moment it was true. A sync that reads
everything twice and finds the same has seen one moment, unless something changed and changed back between the
two. No sync could notice that, so within one pass no fact goes back to what it was before (`FakeSite.begin`).
"""

from __future__ import annotations

import base64
import contextlib
import copy
import itertools
import json
import random
import re
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import parse_qsl, quote, urlsplit

from wardowl.filters import And, Filter, In, Or
from wardowl.types import Document, Hit, Query

BASE = "https://example.atlassian.net"
SPACES = ("DOC", "ENG")  # what the sync is told to copy; the site has a space and a project more
PROJECTS = ("EX", "OPS")
CONFLUENCE_LEVELS = 6  # a page has at most this many rules here: its space, and five items in its tree
JIRA_LEVELS = 3  # the project, the security level, and a comment's visibility

INDEXER = "acc-indexer"
USERS = ("acc-ann", "acc-bob", "acc-cat", "acc-dan")
GROUPS = ("g-staff", "g-hr", "g-eng", "g-ops")
LICENSED = "class:all-licensed-users"
LOGGED_IN = "class:logged-in"
PEOPLE_FIELD, GROUP_FIELD = "customfield_10100", "customfield_10200"

_ACCOUNTS = (*USERS, INDEXER, "acc-somebody-else")
_GATES = (*GROUPS, LICENSED)
_SETS = 1 << len(_GATES)
EVERYONE: int = (1 << len(_ACCOUNTS) * _SETS) - 1
NOBODY = 0
_TREE = 5  # items above one another, at most
_WORD = re.compile(r"\bt\d+q\b")
_READABLE = ("current", "archived")
_SEGMENTS = {
    "pages": "page",
    "blogposts": "blogpost",
    "folders": "folder",
    "whiteboards": "whiteboard",
    "databases": "database",
    "embeds": "embed",
}
_ROLES = {"role-viewer": True, "role-admin": True, "role-custom": False}  # and whether it may view the space
_FAILURES = ("429", "500", "404", "broken", "timeout")


class Violation(AssertionError):
    """The sync broke a criterion."""


class UnknownCall(AssertionError):
    """A request that Atlassian does not document, or that this model does not know."""


class HTTPStatusError(Exception):
    """What `raise_for_status` raises."""


class TimedOut(Exception):
    """A request or a write whose answer never came."""


class StoreError(Exception):
    """A write that the store refused."""


class Stopped(BaseException):
    """The process ended here. Only the harness may catch it."""


# ---- who may read, as a table ---------------------------------------------------------------------


def person(account: str, groups: Iterable[str]) -> int:
    """The place of a person in every table, by account and groups, the classes of users among them."""
    held = frozenset(groups)
    return _ACCOUNTS.index(account) * _SETS + sum(1 << i for i, gate in enumerate(_GATES) if gate in held)


def everybody() -> Iterator[tuple[str, frozenset[str]]]:
    """Each person there could be: every account with every set of groups."""
    for account, chosen in itertools.product(_ACCOUNTS, range(_SETS)):
        yield account, frozenset(gate for i, gate in enumerate(_GATES) if chosen >> i & 1)


def _table(test: Callable[[str, frozenset[str]], bool]) -> int:
    return sum(1 << person(account, groups) for account, groups in everybody() if test(account, groups))


def _is(name: str) -> Callable[[str, frozenset[str]], bool]:
    return lambda account, groups: name == account or name in groups


_ACCOUNT_TABLES = {name: _table(_is(name)) for name in _ACCOUNTS}
_GATE_TABLES = {gate: _table(_is(gate)) for gate in _GATES}


def lets_in(rule: int, account: str, groups: Iterable[str]) -> bool:
    return bool(rule >> person(account, groups) & 1)


def _any(tables: Iterable[int]) -> int:
    found = NOBODY
    for table in tables:
        found |= table
    return found


def _group(name: str) -> int:
    """Everybody who searches is signed in, so that class is everyone."""
    return EVERYONE if name == LOGGED_IN else _GATE_TABLES.get(name, NOBODY)


_LEVEL_FIELD = re.compile(r"allowed_(users|groups)_(\d+)of(\d+)")


def stored_rule(metadata: Mapping[str, Any]) -> int:
    """Who a chunk lets in, from the fields that wardowl's guides describe.

    A reader needs every level of one count, or the plain pair of fields. `"*"` among the groups is everyone.
    """

    def let_in(users: Any, groups: Any) -> int:
        named = [_ACCOUNT_TABLES.get(u, NOBODY) for u in users or ()]
        return _any([*named, *(EVERYONE if g == "*" else _group(g) for g in groups or ())])

    found = let_in(metadata.get("allowed_users"), metadata.get("allowed_groups"))
    for count in {int(m[3]) for name in metadata if (m := _LEVEL_FIELD.fullmatch(name))}:
        every = EVERYONE
        for n in range(1, count + 1):
            fields = (metadata.get(f"allowed_{kind}_{n}of{count}") for kind in ("users", "groups"))
            every &= let_in(*fields)
        found |= every
    return found


def documented_filter(account: str, groups: Iterable[str]) -> Filter:
    """What a search for this person asks the store, for both products' chunks."""
    names = ["*", *groups]
    levels = [
        And(
            *(
                Or(In(f"allowed_users_{n}of{count}", [account]), In(f"allowed_groups_{n}of{count}", names))
                for n in range(1, count + 1)
            )
        )
        for count in (CONFLUENCE_LEVELS, JIRA_LEVELS)
    ]
    return Or(*levels)


def _admits(f: Filter, metadata: Mapping[str, Any]) -> bool:
    if isinstance(f, In):
        value = metadata.get(f.field)
        values = value if isinstance(value, list) else [value]
        return any(isinstance(v, str | int) and not isinstance(v, bool) and v in f.values for v in values)
    found = (_admits(clause, metadata) for clause in f.clauses)
    return all(found) if isinstance(f, And) else any(found)


# ---- the facts ------------------------------------------------------------------------------------

Block = tuple[str, str]
"""A part of a document: "p", "h" or "li" with its words, or "include" or "card" with another item's id."""


@dataclass(frozen=True)
class Content:
    """An item of Confluence. `entries` are the principals named on it, each with "read" or "update"."""

    id: str
    kind: str
    space: str
    title: str
    parent: str | None = None  # such as "folder/1003"
    blocks: tuple[Block, ...] = ()
    version: int = 1
    status: str = "current"
    state: str = "OPEN"
    entries: tuple[tuple[str, str], ...] = ()
    live: bool = False

    @property
    def key(self) -> str:
        return f"{self.kind}/{self.id}"


@dataclass(frozen=True)
class Space:
    id: str
    key: str
    roles: tuple[tuple[str, str], ...]  # principal and role
    permissions: tuple[tuple[str, bool], ...]  # principal, and whether it may view the space or only add pages


@dataclass(frozen=True)
class Comment:
    id: str
    blocks: tuple[Block, ...]
    visibility: str | None = None  # "group:..." or "role:..."


@dataclass(frozen=True)
class Issue:
    id: str
    key: str
    project: str
    summary: str
    blocks: tuple[Block, ...] = ()
    level: str | None = None
    assignee: str | None = None
    reporter: str | None = None
    people: tuple[str, ...] = ()
    picked: tuple[str, ...] = ()
    comments: tuple[Comment, ...] = ()
    updated: int = 0


@dataclass(frozen=True)
class Project:
    id: str
    key: str
    lead: str
    scheme: str
    roles: tuple[tuple[str, tuple[str, ...]], ...]  # role, and its people and groups here
    secured: bool  # its issues can have a security level
    default_level: str | None = None


@dataclass(frozen=True)
class Options:
    """What the model does where Atlassian's documentation is silent. None: it differs from seed to seed."""

    products: tuple[str, ...] = ("confluence", "jira")
    comments: bool = True  # the sync is asked to copy comments too
    lists_lag: bool = True
    """Lists may still give an older state while the site changes. Documented for Jira's search, open for
    Confluence (question O3 of the design). Before a quiet pass they have caught up."""
    live_version_moves: bool | None = None
    """An edit of a live doc gives it a new version number (question O1). The help says that a version begins
    with an editing session and is finished 10 to 15 minutes after it, so several edits can share one."""
    updated_moves: bool | None = True
    """A new security level or comment changes an issue's `updated` (question O4). Seen on a live site on
    2027-01-02 for a new, an edited and a deleted comment and for a new level."""
    trash_is_shown: bool | None = None
    """A page in the trash is answered with its status, rather than with 404."""
    anonymous: bool = False
    """Spaces can be open to the public. Then every signed-in user views them too (confluence.atlassian.com,
    "Assign Space Permissions"). The library gives nobody that access unless it is told to."""
    sources_can_close: bool = False
    """The indexing account can lose a whole space or project. The sync may then report that, or remove it."""


@dataclass
class _Lists:
    """What the lists still show for items that have changed: an older state and whether it was visible."""

    now: dict[str, tuple[Any, bool]] = field(default_factory=dict)
    stale: dict[str, tuple[Any, bool]] = field(default_factory=dict)


def words(text: str) -> frozenset[str]:
    """The words of the site in a text. Each belongs to one item, and no word is ever used twice."""
    return frozenset(_WORD.findall(text))


def _said(title: str, blocks: Iterable[Block]) -> frozenset[str]:
    return words(" ".join([title, *(text for kind, text in blocks if kind in ("p", "h", "li"))]))


_Steps = list[Callable[[], None]]


@dataclass(frozen=True)
class Story:
    """Changes to one item that matter in their order, each at a moment of its own."""

    item: str
    before: list[Callable[[], str]]
    """Makes the item such that the steps matter: to be done before a pass begins."""
    steps: list[Callable[[], str]]
    """To be done while a sync reads the item."""


class FakeSite:
    """A site with random content and permissions. Everything in it is made up.

    The facts are frozen objects that a change replaces, so an older state can be kept for the lists. After
    each change `history` gets what every item says and who may read it at that moment.
    """

    def __init__(self, seed: int, options: Options | None = None) -> None:
        self.rng = random.Random(seed)  # noqa: S311
        self.options = options or Options()
        asked = self.options
        self.live_version_moves = self._settled(asked.live_version_moves)
        self.updated_moves = self._settled(asked.updated_moves)
        self.trash_is_shown = self._settled(asked.trash_is_shown)
        self.unknown: list[str] = []  # calls that no sync may make, kept because a sync can catch the error
        self.changes: list[str] = []
        self.owner: dict[str, str] = {}  # the item each word was written for
        self.history: dict[str, dict[int, list[frozenset[str]]]] = defaultdict(dict)
        self._present: dict[str, tuple[frozenset[str], int]] = {}
        self._lists = _Lists()
        self._past: dict[tuple[str, ...], set[Any]] | None = None
        self._latest: dict[tuple[str, ...], Any] = {}
        self._ids = 1000
        self._clock = self._words = 0
        self.groups: dict[str, frozenset[str]] = {}  # of each account, its class included
        self.mode = self.rng.choice(["PRE_ROLES", "ROLES_TRANSITION", "ROLES"])
        self.role_views = dict(_ROLES)
        self.spaces: dict[str, Space] = {}
        self.content: dict[str, Content] = {}
        self.applications: dict[str, tuple[str, ...]] = {"jira-software": ("g-eng",)}
        self.schemes: dict[str, tuple[str, ...]] = {}
        self.levels: dict[str, tuple[str, ...]] = {}
        self.projects: dict[str, Project] = {}
        self.issues: dict[str, Issue] = {}
        self._build()
        self.record()
        self.settle()

    def _settled(self, value: bool | None) -> bool:
        return self.rng.random() < 0.5 if value is None else value

    def _new_id(self) -> str:
        self._ids += 1
        return str(self._ids)

    def _build(self) -> None:
        rng = self.rng
        for account in _ACCOUNTS[:-1]:
            guest = account == "acc-dan"
            held = [g for g in GROUPS if rng.random() < 0.45]
            self.groups[account] = frozenset([*held, *([] if guest else [LICENSED])])
        if "confluence" in self.options.products:
            for key in (*SPACES, "ELSE"):
                number = self._new_id()
                self.spaces[number] = self._with_indexer(Space(number, key, self._roles(), self._permissions()))
            for kind in rng.sample(["folder", "whiteboard", "database", "embed"], 3) + ["page"] * 7 + ["blogpost"] * 2:
                self._create(kind)
        if "jira" in self.options.products:
            self.levels = {self._new_id(): self._holders() for _ in range(2)}
            self.schemes = {self._new_id(): self._browsers() for _ in range(2)}
            for key in (*PROJECTS, "HID"):
                number, secured = self._new_id(), rng.random() < 0.7
                roles = tuple((role, self._actors()) for role in ("71", "72"))
                default = rng.choice([None, *self.levels]) if secured else None
                lead, scheme = rng.choice(USERS), rng.choice(list(self.schemes))
                self.projects[number] = Project(number, key, lead, scheme, roles, secured, default)
            for _ in range(5):
                self._create_issue()

    def _with_indexer(self, space: Space) -> Space:
        """The indexing account may view every space, as the guide asks, unless sources can close."""
        me = f"user:{INDEXER}"
        roles = [r for r in space.roles if r[0] != me] + [(me, "role-viewer")]
        permissions = [p for p in space.permissions if p[0] != me] + [(me, True)]
        return replace(space, roles=tuple(sorted(roles)), permissions=tuple(sorted(permissions)))

    def _principal(self, *more: str) -> str:
        people = [f"user:{u}" for u in USERS]
        return self.rng.choice([*people, *(f"group:{g}" for g in GROUPS for _ in range(2)), *more])

    def _principals(self, most: int, *more: str) -> list[str]:
        return sorted({self._principal(*more) for _ in range(self.rng.randint(0, most))})

    def _roles(self) -> tuple[tuple[str, str], ...]:
        classes = [LICENSED, *(["class:anonymous-users"] if self.options.anonymous else [])]
        return tuple((p, self.rng.choice(list(_ROLES))) for p in self._principals(5, *classes))

    def _permissions(self) -> tuple[tuple[str, bool], ...]:
        return tuple((p, self.rng.random() < 0.7) for p in self._principals(4))

    def _holders(self) -> tuple[str, ...]:
        special = ["role:71", "role:72", "role:99", "application:jira-software", "application:gone", "logged-in"]
        special += ["anyone", "assignee", "reporter", "lead", "people-field", "group-field", "portal"]
        chosen = {self.rng.choice([self._principal(), self.rng.choice(special)]) for _ in range(self.rng.randint(1, 4))}
        # The indexing account is in most levels. Issues of the others are closed to it.
        return tuple(sorted(chosen | ({f"user:{INDEXER}"} if self.rng.random() < 0.8 else set())))

    def _browsers(self) -> tuple[str, ...]:
        return tuple(sorted({*self._holders(), f"user:{INDEXER}"}))

    def _actors(self) -> tuple[str, ...]:
        return tuple(self._principals(3))

    def _write(self, key: str, count: int) -> str:
        """New words for the item `key`."""
        found = [f"t{self._words + n}q" for n in range(1, count + 1)]
        self._words += count
        self.owner |= dict.fromkeys(found, key)
        return " ".join(found)

    def _blocks(self, key: str, most: int = 9) -> tuple[Block, ...]:
        kinds = ["p", "p", "p", "h", "li"]
        found = [(self.rng.choice(kinds), self._write(key, self.rng.randint(3, 7))) for _ in range(self._some(most))]
        pages = [i.id for i in self.content.values() if i.kind == "page" and i.key != key]
        if pages and key.startswith("page") and self.rng.random() < 0.4:
            other = (self.rng.choice(["include", "include", "card"]), self.rng.choice(pages))
            found.insert(self.rng.randint(0, len(found)), other)
        return tuple(found)

    def _some(self, most: int) -> int:
        return self.rng.choice([0, 1, 2, 3, most // 2, most])

    # ---- what is true ----------------------------------------------------------------------------

    def rule(self, key: str) -> int:
        """Who may read an item now, as a table: the oracle."""
        kind, _, number = key.partition("/")
        if kind == "issue":
            issue = self.issues.get(number)
            return NOBODY if issue is None else self._issue_rule(issue)
        if kind == "comment":
            for issue in self.issues.values():
                for comment in issue.comments:
                    if comment.id == number:
                        return self._issue_rule(issue) & self._shown_to(issue, comment)
            return NOBODY
        item = self.content.get(key)
        return NOBODY if item is None or item.status not in _READABLE else self._tree_rule(item)

    def may_read(self, user: str, key: str) -> bool:
        """Whether this user may read the item now."""
        return lets_in(self.rule(key), user, self.groups[user])

    def text(self, key: str) -> frozenset[str]:
        """The words an item says now. Nothing when it is gone."""
        return self._present.get(key, (frozenset(), NOBODY))[0]

    def _tree_rule(self, item: Content) -> int:
        found = self._space_rule(self.spaces[item.space])
        above: Content | None = item
        while above is not None:
            if above.state == "VIEW_RESTRICTED":
                found &= _any(self._named(principal) for principal, _ in above.entries)
            above = self.content[above.parent] if above.parent else None
        return found

    def _space_rule(self, space: Space) -> int:
        through_roles = [self._named(p) for p, role in space.roles if self.role_views[role]]
        one_by_one = [self._named(p) for p, views in space.permissions if views]
        return _any((through_roles if self.mode != "PRE_ROLES" else []) + (one_by_one if self.mode != "ROLES" else []))

    def _named(self, principal: str) -> int:
        kind, _, name = principal.partition(":")
        if kind == "user":
            return _ACCOUNT_TABLES[name]
        if kind == "group":
            return _GATE_TABLES[name]
        # What anonymous users may view, everybody who is signed in may view too.
        return EVERYONE if name == "anonymous-users" else _GATE_TABLES[principal]

    def _issue_rule(self, issue: Issue) -> int:
        project = self.projects[issue.project]
        found = self._held(self.schemes[project.scheme], issue)
        return found if issue.level is None else found & self._held(self.levels[issue.level], issue)

    def _shown_to(self, issue: Issue, comment: Comment) -> int:
        return EVERYONE if comment.visibility is None else self._held([comment.visibility], issue)

    def _held(self, holders: Iterable[str], issue: Issue | None, project: Project | None = None) -> int:
        """Everyone that one of these holders names. Without an issue, holders that depend on one name nobody."""
        place = project or self.projects[issue.project if issue else ""]
        found = NOBODY
        for holder in holders:
            kind, _, name = holder.partition(":")
            if kind in ("user", "group"):
                found |= self._named(holder)
            elif kind == "role":
                found |= _any(self._named(p) for p in dict(place.roles).get(name, ()))
            elif kind == "application":
                found |= _any(_GATE_TABLES[g] for g in self.applications.get(name, ()))
            elif kind in ("logged-in", "anyone"):
                found = EVERYONE
            elif kind == "lead":
                found |= _ACCOUNT_TABLES[place.lead]
            elif issue is not None and kind in ("assignee", "reporter", "people-field"):
                named = {"assignee": (issue.assignee,), "reporter": (issue.reporter,), "people-field": issue.people}
                found |= _any(_ACCOUNT_TABLES[u] for u in named[kind] if u is not None)
            elif issue is not None and kind == "group-field":
                found |= _any(_GATE_TABLES[g] for g in issue.picked)
            # Customers who may use the portal only ("portal") do not open the issue in Jira.
        return found

    def _seen(self, rule: int) -> bool:
        """Whether the indexing account is among the people of a rule."""
        return lets_in(rule, INDEXER, self.groups[INDEXER])

    def expected(self) -> dict[str, tuple[frozenset[str], int]]:
        """What a search has to find: each item the sync should hold, its words, and who may read them.

        Items in another space or project, and those closed to the indexing account, are not among them.
        """
        found = {}
        for key, (said, rule) in self._present.items():
            kind, _, number = key.partition("/")
            if kind in ("issue", "comment"):
                issue = self.issues.get(number) or next(
                    i for i in self.issues.values() for c in i.comments if c.id == number
                )
                wanted = self.projects[issue.project].key in PROJECTS and (kind == "issue" or self.options.comments)
            else:
                wanted = self.spaces[self.content[key].space].key in SPACES
            if wanted and self._seen(rule):
                found[key] = (said, rule)
        return found

    def closed_sources(self) -> bool:
        """Whether a space or project that the sync is told to copy is closed to the indexing account."""
        spaces = [self._space_rule(s) for s in self.spaces.values() if s.key in SPACES]
        projects = [self._browse(p) for p in self.projects.values() if p.key in PROJECTS]
        return not all(self._seen(rule) for rule in spaces + projects)

    def _browse(self, project: Project) -> int:
        return self._held(self.schemes[project.scheme], None, project)

    def had(self, key: str, said: frozenset[str], rule: int, *, or_wider: bool = False) -> bool:
        """Whether the item said these words, among others, at a moment when exactly `rule` could read it."""
        moments = self.history.get(key, {})
        rules = [r for r in moments if not rule & ~r] if or_wider else [rule]
        return any(said <= text for r in rules for text in moments.get(r, ()))

    # ---- time passes -----------------------------------------------------------------------------

    def record(self) -> None:
        """Keep this moment, and what the lists showed before it. To be called after changing facts by hand."""
        self._clock += 1
        links = [i.key for i in self.content.values() if i.kind == "embed" and (i.state != "OPEN" or i.entries)]
        if links:
            raise ValueError(f"Confluence has no restrictions on Smart Links: {links}")
        odd = [i.id for i in self.issues.values() if i.level is not None and not self.projects[i.project].secured]
        if odd:
            raise ValueError(f"these issues have a security level, and their project has no scheme for one: {odd}")
        present: dict[str, tuple[frozenset[str], int]] = {}
        records: dict[str, tuple[Any, bool]] = {}
        for key, item in self.content.items():
            if item.kind in ("page", "blogpost"):
                rule = self._tree_rule(item)
                records[key] = (item, self._seen(rule))  # a list can be asked for the trash
                if item.status in _READABLE:
                    present[key] = (_said(item.title, item.blocks), rule)
        for number, issue in self.issues.items():
            rule = self._issue_rule(issue)
            records[f"issue/{number}"] = (issue, self._seen(rule))
            present[f"issue/{number}"] = (_said(issue.summary, issue.blocks), rule)
            for comment in issue.comments:
                seen = rule & self._shown_to(issue, comment)
                present[f"comment/{comment.id}"] = (_said("", comment.blocks), seen)
        for key, pair in present.items():
            if self._present.get(key) != pair:
                self.history[key].setdefault(pair[1], []).append(pair[0])
        self._present = present
        for key in dict.fromkeys([*records, *self._lists.now]):  # in an order that does not differ between runs
            old, new = self._lists.now.get(key, (None, False)), records.get(key, (None, False))
            if old != new:
                self._lists.stale.setdefault(key, old)
        self._lists.now = records

    def settle(self) -> None:
        """The lists have caught up with every change."""
        self._lists.stale.clear()

    def _listed(self, kind: str) -> list[Any]:
        """The items of a kind that the indexing account finds in a list, each as it is now or as it was."""
        for key in list(self._lists.stale):
            if not self.options.lists_lag or self.rng.random() < 0.3:
                del self._lists.stale[key]
        shown = {k: v for k, v in (self._lists.now | self._lists.stale).items() if k.startswith(f"{kind}/")}
        return [item for item, seen in shown.values() if seen]

    # ---- changes ---------------------------------------------------------------------------------

    def change(self, hot: str | None = None) -> str:
        """One random change, more often near the item `hot`. Returns what it was."""
        return self._do(self.rng.choice(self._single_changes()), hot)

    def story(self) -> Story:
        """Changes that belong together: what people do before they open something to more readers."""
        makers: list[tuple[str, Callable[[str], tuple[_Steps, _Steps]]]] = []
        if "confluence" in self.options.products:
            pages = [self._clean_then_open] * 2 + [self._close_then_add, self._hand_down, self._hand_up]
            pages += [self._close_then_space, *([self._role_then_space] if self.mode != "PRE_ROLES" else [])]
            makers += [("page", maker) for maker in pages]
        if "jira" in self.options.products:
            issues = [self._clean_then_open_issue, self._level_then_project, self._scheme_then_role]
            issues += [self._comment_then_all, self._comment_then_add] if self.options.comments else []
            makers += [("issue", maker) for maker in issues]
        kind, maker = self.rng.choice(makers)
        name = maker.__name__.strip("_").replace("_", " ")
        found = [key for key in self.expected() if key.startswith(f"{kind}/")]
        if maker in (self._hand_down, self._hand_up):
            found = [key for key in found if self._above(key)] or found
        if not found:
            return Story("", [], [])
        key = self.rng.choice(found)
        before, steps = maker(key)
        return Story(
            key,
            [partial(self._did, f"before {name}", step) for step in before],
            [partial(self._did, name, step) for step in steps],
        )

    def create(self) -> str:
        """A new page or issue in one of the sources that are copied, open to whoever may view its source."""
        if "confluence" in self.options.products and (not self.projects or self.rng.random() < 0.5):
            space = self.rng.choice([n for n, s in self.spaces.items() if s.key in SPACES])
            number = self._new_id()
            title = self._write(f"page/{number}", 1)
            item = Content(number, "page", space, title, None, blocks=self._blocks(f"page/{number}"))
            return self._did("new page", lambda: self.content.update({item.key: item}))
        project, number = self.rng.choice([p for p in self.projects.values() if p.key in PROJECTS]), self._new_id()
        summary, blocks = self._write(f"issue/{number}", 1), self._blocks(f"issue/{number}")
        issue = Issue(number, f"{project.key}-{number}", project.id, summary, blocks, project.default_level)
        return self._did("new issue", lambda: self.issues.update({number: issue}))

    def grow(self, key: str) -> str:
        """An item gets a longer text."""
        kind, _, number = key.partition("/")
        more = tuple(("p", self._write(key, 7)) for _ in range(self.rng.randint(1, 5)))
        if kind == "issue":
            issue = self.issues[number]
            return self._did("longer text", lambda: self._edit_issue(issue, blocks=(*issue.blocks, *more)))
        item = self.content[key]
        return self._did("longer text", lambda: self._edit(item, blocks=(*item.blocks, *more)))

    def hide(self, key: str) -> Callable[[], str]:
        """Close an item to the indexing account. Returns how to show it again, just as it was."""
        kind, _, number = key.partition("/")
        if kind == "issue":
            hidden = next(p.id for p in self.projects.values() if p.key == "HID")
            return self._between(key, self.issues[number], self.projects[hidden])
        state, entries = self.content[key].state, self.content[key].entries
        self._did("hide", lambda: self._put(self.content[key], state="VIEW_RESTRICTED", entries=()))
        return lambda: self._did("show again", lambda: self._put(self.content.get(key), state=state, entries=entries))

    def _between(self, key: str, old: Issue, hidden: Project) -> Callable[[], str]:
        """An issue goes to another project and, when the answer is called, back to the old one."""

        def put(project: str, level: str | None) -> None:
            if old.id in self.issues:
                self._edit_issue(self.issues[old.id], touches=False, project=project, level=level)

        self._did("hide", lambda: put(hidden.id, hidden.default_level))
        return lambda: self._did("show again", lambda: put(old.project, old.level))

    def relocate(self, key: str) -> str:
        """An item goes from one of the sources that are copied to another."""
        kind, _, number = key.partition("/")
        if kind == "issue":
            issue = self.issues[number]
            there = self.rng.choice([p for p in self.projects.values() if p.key in PROJECTS and p.id != issue.project])
            facts: dict[str, Any] = {"project": there.id, "key": f"{there.key}-{number}", "level": there.default_level}
            return self._did("to another project", lambda: self._edit_issue(issue, **facts))
        item = self.content[key]
        space = self.rng.choice([n for n, s in self.spaces.items() if s.key in SPACES and n != item.space])
        return self._did("to another space", lambda: self._move(item, space, None))

    def remove(self, key: str) -> str:
        """Delete an item, or close it, right after something happened to it."""
        kind, _, number = key.partition("/")
        if kind == "comment":
            owner = [i for i in self.issues.values() if any(c.id == number for c in i.comments)]
            if owner:
                kept = tuple(c for c in owner[0].comments if c.id != number)
                return self._did("delete comment", lambda: self._edit_issue(owner[0], comments=kept))
        elif kind == "issue" and number in self.issues:
            return self._did("delete issue", lambda: self._delete_issue(number))
        elif key in self.content and self.content[key].status == "current":
            return self._did("trash", lambda: self._trash(self.content[key]))
        return "nothing to remove"

    def begin(self) -> None:
        """A pass begins: until `end`, a change that brings back an earlier fact is not made."""
        self._latest = self.facts()
        self._past = {fact: {value} for fact, value in self._latest.items()}

    def end(self) -> None:
        self._past = None

    def facts(self) -> dict[tuple[str, ...], Any]:
        """Every single fact that decides who may read something. One that is missing counts as None."""
        found: dict[tuple[str, ...], Any] = {("mode",): self.mode}
        found |= {("role", role): views for role, views in self.role_views.items()}
        for key, item in self.content.items():
            found |= {(key, "state"): item.state, (key, "parent"): item.parent}
            found |= {(key, "space"): item.space, (key, "status"): item.status}
            found |= {(key, "entry", principal): operation for principal, operation in item.entries}
        for number, space in self.spaces.items():
            found |= {(number, "role", principal): role for principal, role in space.roles}
            found |= {(number, "permission", principal): views for principal, views in space.permissions}
        for name, holders in (self.schemes | self.levels | self.applications).items():
            found |= {(name, holder): True for holder in holders}
        for number, project in self.projects.items():
            found |= {(number, "lead"): project.lead, (number, "scheme"): project.scheme}
            found |= {(number, role, actor): True for role, actors in project.roles for actor in actors}
        for number, issue in self.issues.items():
            found |= {(number, "project"): issue.project, (number, "level"): issue.level}
            found |= {(number, "assignee"): issue.assignee, (number, "reporter"): issue.reporter}
            found |= {(number, "named", name): True for name in (*issue.people, *issue.picked)}
            found |= {(comment.id, "visibility"): comment.visibility for comment in issue.comments}
        return found

    def _repeats(self) -> bool:
        """Whether something is again as it was earlier in this pass. If not, this moment becomes part of it."""
        if self._past is None:
            return False
        now = self.facts()
        new = {}
        for fact in {*self._past, *now}:
            value, before = now.get(fact), self._past.get(fact, {None})
            if value != self._latest.get(fact):
                if value in before:
                    return True
                new[fact] = before | {value}
        self._past |= new
        self._latest = now
        return False

    def _did(self, name: str, step: Callable[[], None]) -> str:
        tables = ("content", "spaces", "role_views", "schemes", "levels", "applications", "projects", "issues")
        before = {table: dict(getattr(self, table)) for table in tables}
        mode, groups = self.mode, dict(self.groups)
        step()
        if self._repeats():
            for table, facts in before.items():
                setattr(self, table, facts)
            self.mode, self.groups = mode, groups
            return f"({name}: not made)"
        self.record()
        self.changes.append(name)
        return name

    def _do(self, step: Callable[[str | None], None], hot: str | None) -> str:
        return self._did(step.__name__.strip("_").replace("_", " "), lambda: step(hot))

    def _single_changes(self) -> list[Callable[[str | None], None]]:
        found: list[Callable[[str | None], None]] = [self._change_membership]
        if "confluence" in self.options.products:
            found += [self._change_text, self._change_text, self._change_text, self._change_restriction] * 2
            found += [self._move_content, self._trash_content, self._restore_content, self._archive_content]
            found += [self._create_content, self._change_space, self._change_space, self._change_site]
        if "jira" in self.options.products:
            found += [self._change_issue, self._change_issue, self._change_level, self._change_comment] * 2
            found += [self._new_issue, self._drop_issue, self._move_issue, self._change_people]
            found += [self._change_scheme, self._change_members, self._change_role, self._change_project]
        return found

    def _target(self, kind: str, hot: str | None, *, text_only: bool = True) -> str:
        """A page or an issue, often the one a sync is just reading."""
        if kind == "issue":
            pool = [f"issue/{n}" for n in self.issues]
        else:
            wanted = ("page", "blogpost") if text_only else ("page", "blogpost", "folder", "whiteboard", "database")
            pool = [k for k, i in self.content.items() if i.kind in wanted and i.status == "current"]
        if hot in pool and self.rng.random() < 0.6:
            return str(hot)
        return self.rng.choice(pool) if pool else ""

    def _put(self, item: Content | None, **facts: Any) -> None:
        if item is not None and item.key in self.content:
            self.content[item.key] = replace(self.content[item.key], **facts)

    def _restricted(self, *, seen: bool = False) -> dict[str, Any]:
        """A view restriction, which mostly lets the indexing account in, and always if it has to be `seen`."""
        entries = {p: self.rng.choice(["read", "update"]) for p in self._principals(3)}
        if seen or self.rng.random() < 0.85:
            entries[f"user:{INDEXER}"] = "read"
        return {"state": "VIEW_RESTRICTED", "entries": tuple(sorted(entries.items()))}

    def _children(self, key: str) -> list[Content]:
        return [i for i in self.content.values() if i.parent == key]

    def _branch(self, item: Content) -> list[Content]:
        """The item and everything below it."""
        return [item, *(below for child in self._children(item.key) for below in self._branch(child))]

    def _depth(self, key: str | None) -> int:
        return 0 if key is None else 1 + self._depth(self.content[key].parent)

    def _height(self, item: Content) -> int:
        return 1 + max((self._height(child) for child in self._children(item.key)), default=0)

    def _place(self, height: int, without: Iterable[str] = ()) -> tuple[str, str | None]:
        """A space, and an item there to put something under, or None for the top of the tree."""
        banned = set(without)
        above = [
            i.key
            for i in self.content.values()
            if i.kind != "blogpost" and i.status == "current" and i.key not in banned
            if self._depth(i.key) + height <= _TREE
        ]
        if above and self.rng.random() < 0.75:
            parent = self.rng.choice(above)
            return self.content[parent].space, parent
        return self.rng.choice([*self.spaces, *(s for s, f in self.spaces.items() if f.key in SPACES)]), None

    def _create(self, kind: str) -> None:
        number = self._new_id()
        space, parent = self._place(1)
        item = Content(number, kind, space, self._write(f"{kind}/{number}", 1), None if kind == "blogpost" else parent)
        if kind in ("page", "blogpost"):
            live = kind == "page" and self.rng.random() < 0.2
            item = replace(item, blocks=self._blocks(item.key), live=live)
        self.content[item.key] = item
        if kind != "embed" and self.rng.random() < 0.35:
            self._put(item, **self._restricted())

    def _create_content(self, hot: str | None) -> None:
        if sum(i.status == "current" for i in self.content.values()) < 16:
            self._create(self.rng.choice(["page", "page", "page", "blogpost", "folder"]))

    def _edit(self, item: Content, **facts: Any) -> None:
        """An edit gives a page a new version. A live doc's can keep the version of its editing session."""
        moves = not item.live or self.live_version_moves
        self._put(item, version=self.content[item.key].version + moves, **facts)

    def _shorter_or_new(self, key: str, blocks: tuple[Block, ...]) -> tuple[Block, ...]:
        way = self.rng.randint(0, 3)
        if way == 0 and blocks:  # something is taken out
            out = self.rng.randrange(len(blocks))
            return blocks[:out] + blocks[out + 1 :]
        if way == 1:
            return (*blocks, ("p", self._write(key, 5)))
        if way == 2 and len(blocks) > 2:
            return blocks[:1]
        return self._blocks(key)

    def _change_text(self, hot: str | None) -> None:
        item = self.content.get(self._target("page", hot))
        if item is not None and self.rng.random() < 0.15:
            self._edit(item, title=self._write(item.key, 1))
        elif item is not None:
            self._edit(item, blocks=self._shorter_or_new(item.key, item.blocks))

    def _change_restriction(self, hot: str | None) -> None:
        item = self.content.get(self._target("page", hot, text_only=False))
        way = self.rng.random()
        if way < 0.3:
            self._put(item, state="OPEN")  # Confluence keeps the entries
        elif way < 0.4:
            self._put(item, state="EDIT_RESTRICTED", entries=tuple((p, "update") for p in self._principals(2)))
        else:
            self._put(item, **self._restricted())

    def _move(self, item: Content, space: str, parent: str | None) -> None:
        for below in self._branch(item):
            self._put(below, space=space)
        self._put(item, parent=parent)

    def _move_content(self, hot: str | None) -> None:
        item = self.content.get(self._target("page", hot, text_only=False))
        if item is not None and item.kind != "blogpost":
            self._move(item, *self._place(self._height(item), [i.key for i in self._branch(item)]))

    def _lift_children(self, item: Content) -> None:
        for child in self._children(item.key):
            self._put(child, parent=item.parent)

    def _trash(self, item: Content) -> None:
        self._lift_children(item)
        if item.kind in ("page", "blogpost"):
            self._put(item, status="trashed", parent=None)
        else:
            del self.content[item.key]

    def _trash_content(self, hot: str | None) -> None:
        item = self.content.get(self._target("page", hot, text_only=False))
        if item is not None and sum(i.status == "current" for i in self.content.values()) > 5:
            self._trash(item)

    def _restore_content(self, hot: str | None) -> None:
        away = [i for i in self.content.values() if i.status in ("trashed", "archived") and i.parent is None]
        if not away:
            return
        item = self.rng.choice(away)
        if item.status == "trashed":
            if self.rng.random() < 0.25:
                del self.content[item.key]  # purged
            else:
                self._put(item, status="current")  # at the root of its space
            return
        space, parent = self._place(self._height(item), [i.key for i in self._branch(item)])
        for below in self._branch(item):
            self._put(below, status="current")
        self._move(item, space, parent)

    def _archive_content(self, hot: str | None) -> None:
        item = self.content.get(self._target("page", hot))
        if item is not None and item.kind == "page":
            pages = all(i.kind == "page" for i in self._branch(item))
            self._archive(item, together=pages and self.rng.random() < 0.5)

    def _archive(self, item: Content, *, together: bool) -> None:
        """Out of the tree, with everything below it or without."""
        if together:
            for below in self._branch(item):
                self._put(below, status="archived")
        else:
            self._lift_children(item)
        self._put(item, status="archived", parent=None)

    def _change_space(self, hot: str | None) -> None:
        space = self.rng.choice(list(self.spaces.values()))
        roles, permissions = dict(space.roles), dict(space.permissions)
        principal = self._principal(LICENSED, *(["class:anonymous-users"] if self.options.anonymous else []))
        if self.options.sources_can_close and self.rng.random() < 0.3:
            principal = f"user:{INDEXER}"
        if self.rng.random() < 0.5 and (roles or permissions):
            gone = self.rng.choice([*roles, *permissions])
            roles.pop(gone, None)
            permissions.pop(gone, None)
        else:
            roles[principal] = self.rng.choice(list(_ROLES))
            if not principal.startswith("class:"):
                permissions[principal] = self.rng.random() < 0.7
        changed = replace(space, roles=tuple(sorted(roles.items())), permissions=tuple(sorted(permissions.items())))
        self.spaces[space.id] = changed if self.options.sources_can_close else self._with_indexer(changed)

    def _change_site(self, hot: str | None) -> None:
        """A role gains or loses the permission to view spaces, or the site goes on towards roles."""
        if self.rng.random() < 0.7:
            self.role_views["role-custom"] = not self.role_views["role-custom"]
        else:
            self.mode = {"PRE_ROLES": "ROLES_TRANSITION"}.get(self.mode, "ROLES")

    def _change_membership(self, hot: str | None) -> None:
        account, group = self.rng.choice(_ACCOUNTS[:-1]), self.rng.choice(GROUPS)
        self.groups[account] ^= {group}

    def _close(self, key: str, *, seen: bool = False) -> Callable[[], None]:
        return lambda: self._put(self.content.get(key), **self._restricted(seen=seen))

    def _open(self, key: str) -> Callable[[], None]:
        return lambda: self._put(self.content.get(key), state="OPEN")

    def _clean_then_open(self, key: str) -> tuple[_Steps, _Steps]:
        """A secret is taken out of a page, and then the page is opened."""

        def first(*blocks: Block, keep: int) -> None:
            if (item := self.content.get(key)) is not None:
                self._edit(item, blocks=(*blocks, *item.blocks[keep:]))

        before = [self._close(key, seen=True), lambda: first(("p", self._write(key, 4)), keep=0)]
        if self.content[key].kind == "page" and self.rng.random() < 0.6:
            before.append(lambda: self._put(self.content.get(key), live=True))
        return before, [lambda: first(keep=1), self._open(key)]

    def _close_then_add(self, key: str) -> tuple[_Steps, _Steps]:
        """A page is closed, and then it gets a secret."""

        def add() -> None:
            if (item := self.content.get(key)) is not None:
                self._edit(item, blocks=(*item.blocks, ("p", self._write(key, 4))))

        return [self._open(key)], [self._close(key), add]

    def _hand_down(self, key: str) -> tuple[_Steps, _Steps]:
        """A restriction goes from the item above to the page: at no moment were both open."""
        above = self._above(key)
        return [self._close(above, seen=True), self._open(key)], [self._close(key), self._open(above)]

    def _hand_up(self, key: str) -> tuple[_Steps, _Steps]:
        """The other way round: the item above is closed, and then the page is opened."""
        above = self._above(key)
        return [self._open(above), self._close(key, seen=True)], [self._close(above), self._open(key)]

    def _above(self, key: str) -> str:
        """The next item above this one that can be restricted, or nothing. A Smart Link cannot."""
        item = self.content.get(key)
        while item is not None and item.parent is not None:
            item = self.content[item.parent]
            if item.kind != "embed":
                return item.key
        return ""

    def _assign(self, key: str, role: str | None) -> Callable[[], None]:
        """All who have a licence get a role in the space of this item, and staff the permission; or they lose both."""

        def step() -> None:
            if (item := self.content.get(key)) is None:
                return
            space = self.spaces[item.space]
            roles = {p: r for p, r in space.roles if p != LICENSED} | ({LICENSED: role} if role else {})
            permissions = {p: v for p, v in space.permissions if p != "group:g-staff"}
            permissions |= {"group:g-staff": True} if role == "role-viewer" else {}
            facts: dict[str, Any] = {
                "roles": tuple(sorted(roles.items())),
                "permissions": tuple(sorted(permissions.items())),
            }
            self.spaces[space.id] = replace(space, **facts)

        return step

    def _close_then_space(self, key: str) -> tuple[_Steps, _Steps]:
        """A page is closed, and then its space is opened to all."""
        return [self._open(key), self._assign(key, None)], [self._close(key), self._assign(key, "role-viewer")]

    def _role_then_space(self, key: str) -> tuple[_Steps, _Steps]:
        """A role loses the permission to view spaces, and then everyone gets that role in the page's space."""

        def custom(views: bool) -> None:
            self.role_views["role-custom"] = views

        before = [lambda: custom(True), self._assign(key, None), self._open(key)]
        return before, [lambda: custom(False), self._assign(key, "role-custom")]

    # ---- changes in Jira

    def _edit_issue(self, issue: Issue, *, touches: bool = True, **facts: Any) -> None:
        now = self.issues.get(issue.id)
        if now is not None:
            updated = self._clock if touches or self.updated_moves else now.updated
            self.issues[issue.id] = replace(now, updated=updated, **facts)

    def _issue_people(self) -> dict[str, Any]:
        rng = self.rng
        return {
            "assignee": rng.choice([None, *USERS]),
            "reporter": rng.choice([None, *USERS]),
            "people": tuple(rng.sample(USERS, rng.randint(0, 2))),
            "picked": tuple(rng.sample(GROUPS, rng.randint(0, 1))),
        }

    def _create_issue(self) -> None:
        number, project = self._new_id(), self.rng.choice(list(self.projects.values()))
        level = self.rng.choice([None, *self.levels]) if project.secured else None
        key = f"issue/{number}"
        issue = Issue(number, f"{project.key}-{number}", project.id, self._write(key, 1), self._blocks(key, 4), level)
        issue = replace(issue, updated=self._clock, **self._issue_people())
        self.issues[number] = replace(issue, comments=tuple(self._comment() for _ in range(self.rng.randint(0, 3))))

    def _comment(self) -> Comment:
        number = self._new_id()
        return Comment(number, (("p", self._write(f"comment/{number}", 4)),), self._visibility())

    def _visibility(self) -> str | None:
        """Jira shows a restricted comment only to those it is for, the indexing account included."""
        if self.rng.random() < 0.5:
            return None
        return self.rng.choice([*(f"group:{g}" for g in GROUPS), "role:71", "role:72"])

    def _issue(self, hot: str | None) -> Issue | None:
        return self.issues.get(self._target("issue", hot).partition("/")[2])

    def _change_issue(self, hot: str | None) -> None:
        if (issue := self._issue(hot)) is not None:
            key = f"issue/{issue.id}"
            if self.rng.random() < 0.3:
                self._edit_issue(issue, summary=self._write(key, 1))
            else:
                self._edit_issue(issue, blocks=self._shorter_or_new(key, issue.blocks))

    def _change_level(self, hot: str | None) -> None:
        issue = self._issue(hot)
        if issue is not None and self.projects[issue.project].secured:
            self._edit_issue(issue, touches=False, level=self.rng.choice([None, *self.levels]))

    def _change_people(self, hot: str | None) -> None:
        if (issue := self._issue(hot)) is not None:
            self._edit_issue(issue, **self._issue_people())

    def _change_comment(self, hot: str | None) -> None:
        issue = self._issue(hot)
        if issue is None:
            return
        comments, way = list(issue.comments), self.rng.random()
        if not comments or (way < 0.3 and len(comments) < 5):
            comments.append(self._comment())
        else:
            n = self.rng.randrange(len(comments))
            if way < 0.5:
                del comments[n]
            elif way < 0.75:
                comments[n] = replace(comments[n], visibility=self._visibility())
            else:
                comments[n] = replace(comments[n], blocks=(("p", self._write(f"comment/{comments[n].id}", 4)),))
        self._edit_issue(issue, touches=False, comments=tuple(comments))

    def _new_issue(self, hot: str | None) -> None:
        if len(self.issues) < 8:
            self._create_issue()

    def _delete_issue(self, number: str) -> None:
        del self.issues[number]

    def _drop_issue(self, hot: str | None) -> None:
        issue = self._issue(hot)
        if issue is not None and len(self.issues) > 2:
            self._delete_issue(issue.id)

    def _move_issue(self, hot: str | None) -> None:
        if (issue := self._issue(hot)) is not None:
            project = self.rng.choice(list(self.projects.values()))
            level = project.default_level if project.id != issue.project else issue.level
            self._edit_issue(issue, project=project.id, key=f"{project.key}-{issue.id}", level=level)

    def _change_scheme(self, hot: str | None) -> None:
        scheme = self.rng.choice(list(self.schemes))
        self.schemes[scheme] = self._browsers()
        if self.options.sources_can_close and self.rng.random() < 0.5:
            self.schemes[scheme] = tuple(h for h in self.schemes[scheme] if h != f"user:{INDEXER}")

    def _change_members(self, hot: str | None) -> None:
        self.levels[self.rng.choice(list(self.levels))] = self._holders()

    def _change_role(self, hot: str | None) -> None:
        project = self.rng.choice(list(self.projects.values()))
        roles = {**dict(project.roles), self.rng.choice(["71", "72"]): self._actors()}
        self.projects[project.id] = replace(project, roles=tuple(roles.items()))

    def _change_project(self, hot: str | None) -> None:
        project = self.rng.choice(list(self.projects.values()))
        if self.rng.random() < 0.5:
            self.projects[project.id] = replace(project, lead=self.rng.choice(USERS))
        elif self.rng.random() < 0.7:
            self.projects[project.id] = replace(project, scheme=self.rng.choice(list(self.schemes)))
        else:
            self.applications["jira-software"] = tuple(sorted(self.rng.sample(GROUPS, self.rng.randint(0, 2))))

    def _set_level(self, key: str, *, closed: bool) -> Callable[[], None]:
        """The issue gets a level that the indexing account is in and not everyone is, or none."""
        number, level = key.partition("/")[2], self.rng.choice(list(self.levels))

        def step() -> None:
            issue = self.issues.get(number)
            if issue is not None and self.projects[issue.project].secured:
                if closed:
                    some = {h for h in self.levels[level] if h not in ("logged-in", "anyone")}
                    self.levels[level] = tuple(sorted({*some, f"user:{INDEXER}"}))
                self._edit_issue(issue, touches=False, level=level if closed else None)

        return step

    def _set_project(self, key: str, change: Callable[[Project], None]) -> Callable[[], None]:
        number = key.partition("/")[2]
        return lambda: change(self.projects[self.issues[number].project]) if number in self.issues else None

    def _browse_by(self, key: str, *holders: str, without: Iterable[str] = ()) -> Callable[[], None]:
        def change(project: Project) -> None:
            kept = {*self.schemes[project.scheme], *holders} - {*without}
            self.schemes[project.scheme] = tuple(sorted(kept))

        return self._set_project(key, change)

    def _act_as(self, key: str, *actors: str) -> Callable[[], None]:
        """These are the developers of the issue's project."""

        def change(project: Project) -> None:
            self.projects[project.id] = replace(project, roles=tuple({**dict(project.roles), "71": actors}.items()))

        return self._set_project(key, change)

    def _first_comment(self, key: str, change: Callable[[Comment], Comment]) -> Callable[[], None]:
        number = key.partition("/")[2]

        def step() -> None:
            issue = self.issues.get(number)
            if issue is not None and issue.comments:
                self._edit_issue(issue, touches=False, comments=(change(issue.comments[0]), *issue.comments[1:]))

        return step

    def _clean_then_open_issue(self, key: str) -> tuple[_Steps, _Steps]:
        number = key.partition("/")[2]

        def first(*blocks: Block, keep: int) -> None:
            if (issue := self.issues.get(number)) is not None:
                self._edit_issue(issue, blocks=(*blocks, *issue.blocks[keep:]))

        before = [self._set_level(key, closed=True), lambda: first(("p", self._write(key, 4)), keep=0)]
        return before, [lambda: first(keep=1), self._set_level(key, closed=False)]

    def _level_then_project(self, key: str) -> tuple[_Steps, _Steps]:
        """An issue gets a level, and then its project is opened to all."""
        before = [self._set_level(key, closed=False), self._browse_by(key, without=["logged-in", "anyone"])]
        return before, [self._set_level(key, closed=True), self._browse_by(key, "logged-in")]

    def _scheme_then_role(self, key: str) -> tuple[_Steps, _Steps]:
        """The developers may not browse the project any more, and then all of staff are made developers."""
        before = [self._act_as(key, "user:acc-ann"), self._browse_by(key, "role:71", without=["logged-in", "anyone"])]
        return before, [self._browse_by(key, without=["role:71"]), self._act_as(key, "group:g-staff")]

    def _comment_then_all(self, key: str) -> tuple[_Steps, _Steps]:
        """A secret is taken out of a comment that only some may read, and then the comment is shown to all."""
        before = [
            self._act_as(key, f"user:{INDEXER}", self._principal()),
            self._first_comment(key, lambda c: replace(c, visibility="role:71")),
        ]
        return before, [
            self._first_comment(key, lambda c: replace(c, blocks=(("p", self._write(f"comment/{c.id}", 4)),))),
            self._first_comment(key, lambda c: replace(c, visibility=None)),
        ]

    def _comment_then_add(self, key: str) -> tuple[_Steps, _Steps]:
        """A comment is closed to most, and then it gets a secret."""
        more = self._first_comment(
            key, lambda c: replace(c, blocks=(*c.blocks, ("p", self._write(f"comment/{c.id}", 4))))
        )
        before = [
            self._act_as(key, f"user:{INDEXER}", self._principal()),
            self._first_comment(key, lambda c: replace(c, visibility=None)),
        ]
        return before, [self._first_comment(key, lambda c: replace(c, visibility="role:71")), more]

    # ---- what the API answers ----------------------------------------------------------------------

    def answer(self, method: str, url: str, params: Mapping[str, Any] | None, body: Any) -> Response:
        """The site's answer to the indexing account. What Atlassian does not document raises `UnknownCall`."""
        try:
            return self._answer(method, url, params, body)
        except UnknownCall as exc:
            self.unknown.append(str(exc))
            raise

    def _answer(self, method: str, url: str, params: Mapping[str, Any] | None, body: Any) -> Response:
        parts = urlsplit(url)
        _known(f"{parts.scheme}://{parts.netloc}" == BASE, f"a request to another site: {url}")
        asked = dict(parse_qsl(parts.query, keep_blank_values=True, strict_parsing=bool(parts.query)))
        for name, value in (params or {}).items():
            _known(isinstance(value, str | int), f"{parts.path} with {name}={value!r}; a list is given with commas")
            asked[name] = str(value).lower() if isinstance(value, bool) else str(value)
        call = _Call(method, parts.path, asked, body)
        for prefix, product, found in (
            ("/wiki/api/v2/", "confluence", self._confluence),
            ("/rest/api/3/", "jira", self._jira),
        ):
            if parts.path.startswith(prefix):
                _known(product in self.options.products, f"{product} is not part of this scenario", call)
                return found(call, parts.path[len(prefix) :].split("/"))
        raise UnknownCall(f"{'no such address'}: {call}")

    def _confluence(self, call: _Call, path: list[str]) -> Response:
        _known(call.method == "get" and call.body is None, "Confluence is only read", call)
        first, rest = path[0], path[1:]
        if first == "space-role-mode" and not rest:
            call.allow()
            return Response({"mode": self.mode})
        if first == "space-roles" and not rest:
            call.allow("limit", "cursor")
            return self._page(call, [(role, self._role(role)) for role in self.role_views])
        if first == "spaces":
            return self._space_answer(call, rest)
        kind = _SEGMENTS.get(first)
        _known(kind is not None, "no such address", call)
        if not rest:
            _known(kind in ("page", "blogpost"), "no such list", call)
            call.allow("id", "space-id", "status", "body-format", "limit", "cursor")
            ids, spaces = call.ids("id"), call.ids("space-id")
            wanted = [i for i in self._listed(str(kind)) if not ids or i.id in ids]
            return self._content_list(call, str(kind), [i for i in wanted if not spaces or i.space in spaces])
        _known(rest[0].isdigit(), "an id is a number", call)
        item = self.content.get(f"{kind}/{rest[0]}")
        shown = item is not None and self._seen(self._tree_rule(item))
        if item is not None and item.status == "trashed" and not self.trash_is_shown:
            shown = False
        if len(rest) == 1:
            call.allow(*(["body-format"] if kind in ("page", "blogpost") else []))
            representation = call.one_of("body-format", "atlas_doc_format", "storage", "view", "export_view")
            return Response(self._content_body(item, representation)) if item is not None and shown else _gone()
        _known(rest[1:] in (["restriction-state"], ["permissions"]) and kind != "embed", "no such address", call)
        call.allow(*(["limit", "cursor"] if rest[1] == "permissions" else []))
        if item is None or not shown:
            return _gone()
        if rest[1] == "restriction-state":
            set_by = {} if item.state == "OPEN" else {"createdBy": INDEXER, "createdAt": _time(0)}
            return Response({"state": item.state, **set_by})
        entries = []
        for principal, operation in item.entries:
            named, _, name = principal.partition(":")
            entry = {"operation": operation, "principal": {"principalType": named, "principalId": name}}
            entries.append((principal, entry))
        return self._page(call, entries)

    def _role(self, role: str) -> dict[str, Any]:
        allowed = ["create/comment", *(["read/space"] if self.role_views[role] else [])]
        kind = "CUSTOM" if role == "role-custom" else "SYSTEM"
        return {"id": role, "type": kind, "name": "A role", "description": "", "spacePermissions": allowed}

    def _space_answer(self, call: _Call, rest: list[str]) -> Response:
        if not rest:
            call.allow("keys", "ids", "limit", "cursor")
            keys, ids = call.asked.get("keys", "").split(","), call.ids("ids")
            found = []
            for space in self.spaces.values():
                asked = space.key in keys or space.id in ids or not {"keys", "ids"} & set(call.asked)
                if asked and self._seen(self._space_rule(space)):
                    facts = {"id": space.id, "key": space.key, "name": "A space", "type": "global", "status": "current"}
                    found.append((space.id, facts))
            return self._page(call, found)
        space_or_none = self.spaces.get(rest[0])
        _known(len(rest) == 2, "no such address", call)
        if rest[1] in ("pages", "blogposts"):
            call.allow("status", "body-format", "limit", "cursor")
            self._list_form(call, _SEGMENTS[rest[1]])
            _part(call)
        elif rest[1] in ("permissions", "role-assignments"):
            call.allow("limit", "cursor")
        else:
            raise UnknownCall(f"{'no such address'}: {call}")
        if space_or_none is None or not self._seen(self._space_rule(space_or_none)):
            return _gone()
        space = space_or_none
        if rest[1] in ("pages", "blogposts"):
            kind = _SEGMENTS[rest[1]]
            return self._content_list(call, kind, [i for i in self._listed(kind) if i.space == space.id])
        if rest[1] == "role-assignments":
            types = {"user": "USER", "group": "GROUP", "class": "ACCESS_CLASS"}
            assigned = []
            for principal, role in space.roles:
                named, _, name = principal.partition(":")
                who = {"principalType": types[named], "principalId": name}
                assigned.append((principal, {"principal": who, "roleId": role}))
            return self._page(call, assigned)
        granted = []
        for principal, views in space.permissions:
            named, _, name = principal.partition(":")
            for key, target in [("create", "page"), *([("read", "space")] if views else [("read", "comment")])]:
                number = f"{principal}/{key}"
                operation = {"key": key, "targetType": target}
                granted.append(
                    (number, {"id": number, "principal": {"type": named, "id": name}, "operation": operation})
                )
        return self._page(call, granted)

    def _list_form(self, call: _Call, kind: str) -> tuple[list[str], str | None]:
        """The statuses and the representation of the bodies that a list is asked for."""
        every = ("current", "archived", "trashed", "deleted") if kind == "page" else ("current", "trashed", "deleted")
        status = call.asked.get("status", "current,archived" if kind == "page" else "current").split(",")
        _known(set(status) <= set(every), f"no such status for a {kind}", call)
        return status, call.one_of("body-format", "atlas_doc_format", "storage")

    def _content_list(self, call: _Call, kind: str, items: list[Content]) -> Response:
        status, representation = self._list_form(call, kind)
        listed = [(i.id, self._content_body(i, representation, bulk=True)) for i in items if i.status in status]
        return self._page(call, listed)

    def _content_body(self, item: Content, representation: str | None, *, bulk: bool = False) -> dict[str, Any]:
        found: dict[str, Any] = {"id": item.id, "status": item.status, "title": item.title, "spaceId": item.space}
        found |= {"authorId": INDEXER, "createdAt": _time(0), "_links": {"webui": f"/spaces/x/{item.key}"}}
        found["version"] = {"number": item.version, "createdAt": _time(item.version), "message": "", "minorEdit": False}
        if item.kind != "blogpost":
            above = item.parent.split("/") if item.parent else [None, None]
            found |= {"parentType": above[0], "parentId": above[1], "position": 1}
        if bulk and item.kind == "page":  # the answer about one page does not document it
            found["subtype"] = "live" if item.live else None
        if representation == "atlas_doc_format":
            value = json.dumps(document(item.blocks))
        elif representation == "storage":
            value = self._markup(item, rendered=False)
        elif representation is not None:
            value = self._markup(item, rendered=True)
        if representation is not None:
            found["body"] = {representation: {"representation": representation, "value": value}}
        return found

    def _markup(self, item: Content, *, rendered: bool) -> str:
        """HTML. Rendered, it holds the text of the pages it includes, as the indexing account may see them."""
        parts = []
        for kind, text in item.blocks:
            other = self.content.get(f"page/{text}")
            if kind in ("p", "h", "li"):
                tag = {"p": "p", "h": "h2", "li": "li"}[kind]
                parts.append(f"<{tag}>{text}</{tag}>")
            elif kind == "card":
                parts.append(f'<a href="{BASE}/wiki/spaces/x/pages/{text}">{BASE}/wiki/spaces/x/pages/{text}</a>')
            elif not rendered:
                parts.append(f'<ac:structured-macro ac:name="include"><ri:page ri:content-id="{text}"/>')
            elif other is not None and self._seen(self.rule(other.key)):
                parts += [f"<p>{said}</p>" for k, said in other.blocks if k in ("p", "h", "li")]
            else:
                parts.append("<p>Unable to render include</p>")
        return "".join(parts)

    def _page(self, call: _Call, entries: Iterable[tuple[str, dict[str, Any]]]) -> Response:
        """A part of a list, after the entry the cursor names. It can be shorter than the limit asked for."""
        limit, after = _part(call)
        ordered = sorted((e for e in entries if e[0] > after), key=lambda e: e[0])
        size = min(limit, self.rng.randint(1, 5))
        links: dict[str, Any] = {"base": f"{BASE}/wiki"}
        if len(ordered) > size:
            cursor = base64.b64encode(json.dumps([call.path, ordered[size - 1][0]]).encode()).decode()
            kept = [f"{k}={quote(v, safe='')}" for k, v in call.asked.items() if k != "cursor"]
            links["next"] = f"{call.path}?{'&'.join([*kept, f'cursor={quote(cursor, safe=str())}'])}"
        return Response({"results": [body for _, body in ordered[:size]], "_links": links})

    # ---- Jira

    def _jira(self, call: _Call, path: list[str]) -> Response:
        where = "/".join("#" if part.isdigit() else part for part in path)
        if call.method == "post":
            _known(not call.asked and isinstance(call.body, Mapping), "a request without a body", call)
            if where == "search/jql":
                return self._search(call)
            _known(where == "issue/bulkfetch", "no such address", call)
            return self._bulkfetch(call)
        _known(call.body is None, "a body in a GET", call)
        if where == "mypermissions":
            call.allow("permissions")
            names = call.asked.get("permissions", "").split(",")
            _known(names == ["ADMINISTER"], "this model knows one permission", call)
            return Response({"permissions": {"ADMINISTER": {"key": "ADMINISTER", "havePermission": True}}})
        if path[0] == "issue" and len(path) in (2, 3) and re.fullmatch(r"([A-Z]+-)?\d+", path[1]):
            return self._issue_answer(call, path)
        if where == "issuesecurityschemes/level/member":
            call.allow("startAt", "maxResults", "levelId")
            entries = [
                {"id": n, "issueSecurityLevelId": int(level), "holder": self._holder(holder)}
                for level, holders in self.levels.items()
                for n, holder in enumerate(holders)
                if level in call.ids("levelId") or "levelId" not in call.asked
            ]
            return self._slice(call, "values", entries, last=True)
        if path[0] == "applicationrole" and len(path) == 2:
            call.allow()
            groups = self.applications.get(path[1])
            if groups is None:
                return _gone()
            return Response({"key": path[1], "groupDetails": [{"groupId": g, "name": "A group"} for g in groups]})
        _known(path[0] == "project" and len(path) >= 2, "no such address", call)
        return self._project_answer(call, path[1:])

    def _project_answer(self, call: _Call, path: list[str]) -> Response:
        found = [p for p in self.projects.values() if path[0] in (p.id, p.key) and self._seen(self._browse(p))]
        below = path[1:]
        if not below:
            call.allow("expand")
            _known(call.asked.get("expand") in (None, "lead"), "not in this model", call)
        elif below == ["permissionscheme"]:
            call.allow("expand")
            _known(call.asked.get("expand") == "permissions", "not in this model", call)
        else:
            known = below in (["issuesecuritylevelscheme"], ["role"]) or (len(below) == 2 and below[0] == "role")
            _known(known, "no such address", call)
            call.allow()
        if not found:
            return _gone()
        project = found[0]
        if not below:
            facts = {"id": project.id, "key": project.key, "style": "classic", "archived": False}
            return Response({**facts, "lead": {"accountId": project.lead, "displayName": "A person"}})
        if below == ["permissionscheme"]:
            grants = [{"id": 1, "permission": "ADMINISTER_PROJECTS", "holder": {"type": "anyone"}}]
            for n, holder in enumerate(self.schemes[project.scheme], 2):
                grants.append({"id": n, "permission": "BROWSE_PROJECTS", "holder": self._holder(holder)})
            return Response({"id": int(project.scheme), "name": "A scheme", "permissions": grants})
        if below == ["issuesecuritylevelscheme"]:
            return Response({"id": 1, "levels": [{"id": n} for n in self.levels]}) if project.secured else _gone()
        names = {"71": "Developers", "72": "Reviewers"}
        address = f"{BASE}/rest/api/3/project/{project.id}/role"
        if below == ["role"]:
            return Response({name: f"{address}/{number}" for number, name in names.items()})
        if below[1] not in names:
            return _gone()
        actors: list[dict[str, Any]] = []
        for principal in dict(project.roles).get(below[1], ()):
            kind, _, name = principal.partition(":")
            held = {"actorUser": {"accountId": name}} if kind == "user" else {"actorGroup": {"groupId": name}}
            actors.append({"id": len(actors), "type": f"atlassian-{kind}-role-actor", **held})
        return Response({"id": int(below[1]), "name": names[below[1]], "actors": actors})

    def _holder(self, holder: str) -> dict[str, Any]:
        kind, _, name = holder.partition(":")
        types = {
            "role": "projectRole",
            "application": "applicationRole",
            "logged-in": "applicationRole",
            "lead": "projectLead",
            "people-field": "userCustomField",
            "group-field": "groupCustomField",
            "portal": "sd.customer.portal.only",
        }
        name = {"people-field": PEOPLE_FIELD, "group-field": GROUP_FIELD}.get(kind, name)
        named = {"parameter": "A group" if kind == "group" else name, "value": name} if name else {}
        return {"type": types.get(kind, kind), **named}

    def _find_issue(self, name: str) -> Issue | None:
        """By id or key. The numbers in keys are never given again here, so an old key finds a moved issue."""
        issue = self.issues.get(name.rpartition("-")[2])
        return issue if issue is not None and self._seen(self._issue_rule(issue)) else None

    def _issue_answer(self, call: _Call, path: list[str]) -> Response:
        issue = self._find_issue(path[1])
        if len(path) == 2:
            call.allow("fields")
            fields = call.asked.get("fields", "").split(",")
            _known("fields" in call.asked, "name the fields, or the answer holds everything", call)
            self._known_fields(fields, call)
            return _gone() if issue is None else Response(self._issue_body(issue, fields, newest=2))
        _known(path[2] == "comment", "no such address", call)
        call.allow("startAt", "maxResults", "orderBy")
        call.one_of("orderBy", "created")
        if issue is None:
            return _gone()
        return self._slice(call, "comments", [self._comment_body(issue, c) for c in self._shown(issue)])

    def _known_fields(self, fields: Iterable[str], call: _Call) -> None:
        known = {"summary", "description", "comment", "updated", "project", "security", "assignee", "reporter"}
        other = set(fields) - known - {PEOPLE_FIELD, GROUP_FIELD}
        _known(not other, f"fields that are not in this model, {sorted(other)}", call)

    def _shown(self, issue: Issue) -> list[Comment]:
        return [c for c in issue.comments if self._seen(self._issue_rule(issue) & self._shown_to(issue, c))]

    def _comment_body(self, issue: Issue, comment: Comment) -> dict[str, Any]:
        found: dict[str, Any] = {"id": comment.id, "body": document(comment.blocks), "created": _time(0)}
        if comment.visibility is not None:
            kind, _, name = comment.visibility.partition(":")
            called = {"71": "Developers", "72": "Reviewers"}.get(name, name)
            value = "A group" if kind == "group" else called
            found["visibility"] = {"type": kind, "value": value, "identifier": called}
        return found

    def _issue_body(self, issue: Issue, fields: Iterable[str], *, newest: int) -> dict[str, Any]:
        """An issue with the fields asked for. Of many comments only the newest are in the issue's answer."""
        shown = self._shown(issue) if issue.id in self.issues else []

        def people(names: Iterable[str]) -> list[dict[str, Any]]:
            return [{"accountId": name, "displayName": "A person"} for name in names]

        values = {
            "summary": issue.summary,
            "description": document(issue.blocks) if issue.blocks else None,
            "updated": _time(issue.updated),
            "project": {"id": issue.project, "key": self.projects[issue.project].key},
            "assignee": people([issue.assignee])[0] if issue.assignee else None,
            "reporter": people([issue.reporter])[0] if issue.reporter else None,
            PEOPLE_FIELD: people(issue.people) or None,
            GROUP_FIELD: [{"groupId": g, "name": "A group"} for g in issue.picked] or None,
            "comment": {
                "comments": [self._comment_body(issue, c) for c in shown[-newest:]],
                "startAt": 0,
                "maxResults": newest,
                "total": len(shown),
            },
        }
        if self.projects[issue.project].secured:
            values["security"] = None if issue.level is None else {"id": issue.level, "name": "A level"}
        return {"id": issue.id, "key": issue.key, "fields": {f: values[f] for f in fields if f in values}}

    def _bulkfetch(self, call: _Call) -> Response:
        names, fields = call.body.get("issueIdsOrKeys"), call.body.get("fields")
        _known(set(call.body) <= {"issueIdsOrKeys", "fields", "fieldsByKeys"}, "not in this model", call)
        _known(isinstance(names, list) and 1 <= len(names) <= 100, "1 to 100 issues at once", call)
        _known(isinstance(fields, list), "name the fields", call)
        self._known_fields(fields, call)
        found = {i.id: i for name in names if (i := self._find_issue(str(name))) is not None}
        return Response({"issues": [self._issue_body(i, fields, newest=4) for i in found.values()], "issueErrors": []})

    def _search(self, call: _Call) -> Response:
        allowed = {"jql", "fields", "maxResults", "nextPageToken", "reconcileIssues", "fieldsByKeys"}
        _known(set(call.body) <= allowed, "not in this model", call)
        projects, descending = self._read_jql(str(call.body.get("jql")), call)
        wanted = [p for p in self.projects.values() if p.key in projects or p.id in projects]
        if len(wanted) < len(projects) or not all(self._seen(self._browse(p)) for p in wanted):
            return Response({"errorMessages": ["The value does not exist for the field 'project'."]}, 400)
        for number in call.body.get("reconcileIssues") or ():
            self._lists.stale.pop(f"issue/{number}", None)
        places = {p.id for p in wanted}
        found = [i for i in self._listed("issue") if i.project in places]
        found.sort(key=lambda i: int(i.id), reverse=descending)
        token = call.body.get("nextPageToken")
        if token is not None:
            _known(isinstance(token, str) and token.startswith("after-"), "not a token of this site", call)
            after = int(token.removeprefix("after-"))
            found = [i for i in found if (int(i.id) < after if descending else int(i.id) > after)]
        asked = call.body.get("maxResults", 50)
        _known(isinstance(asked, int) and 1 <= asked <= 5000, "maxResults is 1 to 5000", call)
        size = min(asked, self.rng.randint(1, 5))
        fields = call.body.get("fields") or ["id"]
        self._known_fields(set(fields) - {"id"}, call)
        issues = [self._issue_body(i, fields, newest=2) if fields != ["id"] else {"id": i.id} for i in found[:size]]
        more = {"nextPageToken": f"after-{found[size - 1].id}"} if len(found) > size else {}
        return Response({"issues": issues, "isLast": not more, **more})

    @staticmethod
    def _read_jql(jql: str, call: _Call) -> tuple[set[str], bool]:
        """The projects a query names, and whether the newest issue comes first. Other queries are not known."""
        names = r'"?\w+"?'
        form = rf"\s*project\s*(?:=\s*({names})|in\s*\(\s*({names}(?:\s*,\s*{names})*)\s*\))"
        found = re.fullmatch(form + r"(?:\s+order\s+by\s+(?:id|key|created)(?:\s+(asc|desc))?)?\s*", jql, re.I)
        if found is None:
            raise UnknownCall(f"{'a query this model does not know'}: {call}")
        chosen = re.findall(r"\w+", found[1] or found[2])
        return set(chosen), "order" not in jql.lower() or (found[3] or "").lower() == "desc"

    def _slice(self, call: _Call, name: str, entries: list[dict[str, Any]], *, last: bool = False) -> Response:
        start, asked = call.number("startAt", 0), call.number("maxResults", 50)
        end = start + min(asked, self.rng.randint(1, 4))
        body = {name: entries[start:end], "startAt": start, "maxResults": end - start, "total": len(entries)}
        return Response(body | ({"isLast": end >= len(entries)} if last else {}))

    def excused(self, path: str) -> frozenset[str] | None:
        """The items that an answer of 404 at this address says are gone or hidden. None: no item, so an error."""
        parts = path.split("/")
        if path.startswith("/wiki/"):
            first, rest = parts[4], parts[5:]
            if first == "spaces" and rest[1:] in (["permissions"], ["role-assignments"]):
                return frozenset(k for k, i in self.content.items() if i.space == rest[0])
            item = self.content.get(f"{_SEGMENTS[first]}/{rest[0]}") if first in _SEGMENTS and rest else None
            return None if item is None else frozenset(i.key for i in self._branch(item))
        first, rest = parts[4], parts[5:]
        issues = list(self.issues.values())
        if first == "issue" and rest and rest[0] != "bulkfetch":
            issues = [i for i in issues if i.id == rest[0].rpartition("-")[2]]
        elif first == "project":
            issues = [i for i in issues if rest[0] in (i.project, self.projects[i.project].key)]
        elif first not in ("applicationrole", "issuesecurityschemes"):
            return None
        return frozenset(k for i in issues for k in [f"issue/{i.id}", *(f"comment/{c.id}" for c in i.comments)])


def _known(condition: bool, otherwise: str, call: _Call | None = None) -> None:
    if not condition:
        raise UnknownCall(otherwise if call is None else f"{otherwise}: {call}")


def _part(call: _Call) -> tuple[int, str]:
    """Which part of a list is asked for: how many entries at most, and the last one the client has."""
    limit, after = call.number("limit", 25), ""
    _known(1 <= limit <= 250, "a limit is 1 to 250", call)
    if "cursor" in call.asked:
        try:
            path, after = json.loads(base64.b64decode(call.asked["cursor"], validate=True))
        except (ValueError, TypeError):
            raise UnknownCall(f"{'not a cursor of this site'}: {call}") from None
        _known(path == call.path, "a cursor of another list", call)
    return limit, after


def _time(moment: int) -> str:
    return f"2027-01-02T{moment // 3600:02}:{moment // 60 % 60:02}:{moment % 60:02}.000+0000"


def document(blocks: Iterable[Block]) -> dict[str, Any]:
    """Blocks in the Atlassian Document Format. What an include macro or a Smart Link shows is not in it."""
    content: list[dict[str, Any]] = []
    for kind, text in blocks:
        words_ = [{"type": "text", "text": text}]
        paragraph = {"type": "paragraph", "content": words_}
        if kind == "h":
            content.append({"type": "heading", "attrs": {"level": 2}, "content": words_})
        elif kind == "li":
            content.append({"type": "bulletList", "content": [{"type": "listItem", "content": [paragraph]}]})
        elif kind == "include":
            attrs = {"extensionType": "com.atlassian.confluence.macro.core", "extensionKey": "include"}
            named = {"parameters": {"macroParams": {"": {"value": f"Page {text}"}}}}
            content.append({"type": "extension", "attrs": {"layout": "default", **attrs, **named}})
        elif kind == "card":
            content.append({"type": "blockCard", "attrs": {"url": f"{BASE}/wiki/spaces/x/pages/{text}"}})
        else:
            content.append(paragraph)
    return {"type": "doc", "version": 1, "content": content}


@dataclass(frozen=True)
class _Call:
    method: str
    path: str
    asked: dict[str, str]
    body: Any = None

    def __str__(self) -> str:
        return f"{self.method.upper()} {self.path} {self.asked or self.body or ''}".rstrip()

    def allow(self, *names: str) -> None:
        other = sorted(set(self.asked) - set(names))
        _known(not other, f"parameters that are not in this model, {other}: {self}")

    def one_of(self, name: str, *values: str) -> str | None:
        value = self.asked.get(name)
        _known(value is None or value in values, f"{name} cannot be {value!r} here: {self}")
        return value

    def ids(self, name: str) -> list[str]:
        found = [n for n in self.asked.get(name, "").split(",") if n]
        _known(all(n.isdigit() for n in found) and len(found) <= 250, f"{name} holds up to 250 numbers: {self}")
        return found

    def number(self, name: str, default: int) -> int:
        value = self.asked.get(name, str(default))
        _known(value.isdigit(), f"{name} is a number: {self}")
        return int(value)


class Response:
    """An answer with the parts of httpx's that a sync needs."""

    def __init__(self, body: Any, status_code: int = 200, *, headers: Mapping[str, str] | None = None) -> None:
        # Through text, as over the wire: the caller cannot change the site, and sees no Python object of it.
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.status_code = status_code
        self.headers = {"content-type": "application/json", **(headers or {})}

    @property
    def content(self) -> bytes:
        return self.text.encode()

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> Response:
        if self.status_code >= 400:
            raise HTTPStatusError(f"HTTP {self.status_code}")
        return self


def _gone() -> Response:
    return Response({"errors": [{"status": 404, "code": "NOT_FOUND", "title": "Not found"}]}, 404)


# ---- one run of the command -----------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    """A request ("get" or "post", with its path) or a write ("add", "set_metadata" or "delete", with a chunk's id)."""

    number: int
    kind: str
    what: str

    @property
    def writes(self) -> bool:
        return self.kind not in ("get", "post")


Script = Callable[[Step], str | None]
"""Called before every step. It can change the site, and says what happens to the step: None (nothing), "stop", for
a request one of "429", "500", "404", "broken" (half an answer) and "timeout", for a write "refused", "lost" (it is
made, and the answer is an error) and "stop-after"."""


class Process:
    """One run of the command, seen from outside. Once it is stopped it can do nothing more."""

    def __init__(
        self, script: Script | None = None, on_stop: Callable[[], None] | None = None, *, limit: int = 20_000
    ) -> None:
        self.script, self.on_stop, self.limit = script, on_stop, limit
        self.steps = self.writes = 0
        self.stopped = self.endless = False
        self.last: Step | None = None

    def enter(self, kind: str, what: str) -> str | None:
        if self.stopped:
            raise Stopped
        if self.steps >= self.limit:
            self.stopped = self.endless = True
            raise Stopped
        step = self.last = Step(self.steps, kind, what)
        self.steps += 1
        self.writes += step.writes
        outcome = self.script(step) if self.script is not None else None
        if outcome == "stop":
            self.stop()
        return outcome

    def stop(self) -> NoReturn:
        self.stopped = True
        if self.on_stop is not None:
            self.on_stop()
        raise Stopped


class Client:
    """What a sync gets in place of an `httpx.Client` that carries the indexing account's credentials."""

    def __init__(self, site: FakeSite, process: Process | None = None) -> None:
        self.site = site
        self.process = process or Process()

    def get(
        self, url: str, *, params: Mapping[str, Any] | None = None, headers: Any = None, timeout: Any = None
    ) -> Response:
        return self._send("get", url, params, None)

    def post(
        self,
        url: str,
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Any = None,
        timeout: Any = None,
    ) -> Response:
        return self._send("post", url, params, json)

    def _send(self, method: str, url: str, params: Mapping[str, Any] | None, body: Any) -> Response:
        outcome = self.process.enter(method, urlsplit(url).path)
        answer = self.site.answer(method, url, params, body)  # first, so that an unknown call is always noticed
        if outcome is None:
            return answer
        if outcome == "timeout":
            raise TimedOut(f"no answer from {urlsplit(url).path}")
        if outcome == "broken":
            return Response(answer.text[: len(answer.text) // 2])
        if outcome == "404":
            return _gone()
        if outcome in ("429", "500"):
            return Response({"message": "Try again later"}, int(outcome), headers={"retry-after": "0"})
        raise ValueError(f"a request cannot have the outcome {outcome!r}")


# ---- the store ------------------------------------------------------------------------------------


class FakeStore:
    """The writing and searching side of wardowl's backends, in memory. It checks criterion 2 after every write.

    Each chunk of a call is a write of its own, since real stores take a large call in batches and can fail
    between two of them. What it finds goes into `violations`, because a sync may catch an exception: the harness
    raises it after the pass. `strict=False` lets a chunk be read by fewer people than the item ever allowed.
    """

    supports_filters = True
    exact_search = True

    def __init__(self, site: FakeSite, *, strict: bool = True) -> None:
        self.site = site
        self.strict = strict
        self.process = Process()
        self.chunks: dict[str, Document] = {}
        self.violations: list[str] = []

    def add(self, documents: Iterable[Document], embeddings: Iterable[Sequence[float]] | None = None) -> None:
        """Store chunks, each in place of the one with its id."""
        found = list(documents)
        if embeddings is not None and len(list(embeddings)) != len(found):
            raise ValueError("one embedding per document is required")
        # Checked whole before the first is written, as the backends do.
        ready = [Document(d.id, d.text, json.loads(json.dumps(dict(d.metadata)))) for d in found]
        for chunk in ready:
            self._write("add", chunk.id, chunk)

    def set_metadata(self, metadata: Mapping[str, Mapping[str, Any]]) -> frozenset[str]:
        """Replace the metadata of stored chunks and keep their text. Returns the ids that were stored."""
        ready = {name: json.loads(json.dumps(dict(new))) for name, new in metadata.items()}
        changed = set()
        for name, new in ready.items():
            old = self.chunks.get(name)
            self._write("set_metadata", name, None if old is None else Document(name, old.text, new))
            if old is not None:
                changed.add(name)
        return frozenset(changed)

    def delete(self, ids: Iterable[str]) -> frozenset[str]:
        """Remove chunks. Returns the ids that were stored."""
        removed = set()
        for name in list(dict.fromkeys(ids)):
            if name in self.chunks:
                removed.add(name)
            self._write("delete", name, None)
        return frozenset(removed)

    def _write(self, kind: str, name: str, chunk: Document | None) -> None:
        outcome = self.process.enter(kind, name)
        if outcome == "refused":
            raise StoreError("the store refused a write")
        if kind == "delete":
            self.chunks.pop(name, None)
        elif chunk is not None:
            self.chunks[name] = chunk
            self.check(chunk)
        if outcome == "stop-after":
            self.process.stop()
        if outcome == "lost":
            raise TimedOut("the store did not answer")
        if outcome is not None and outcome != "refused":
            raise ValueError(f"a write cannot have the outcome {outcome!r}")

    def owners(self, text: str) -> dict[str, frozenset[str]]:
        """The items whose words a text holds, with those words."""
        found: dict[str, set[str]] = defaultdict(set)
        for word in sorted(words(text)):
            found[self.site.owner.get(word, "nowhere")].add(word)
        return {key: frozenset(said) for key, said in found.items()}

    def check(self, chunk: Document) -> None:
        """Criterion 2: these words and these readers belonged together at some moment.

        A chunk can hold words of several items, such as a comment with the title of its issue. It is for those who
        may read all of them: nobody may find it who could not read each item, and one item had just these readers.
        """
        rule = stored_rule(chunk.metadata)
        if not any(name.startswith(("allowed_users", "allowed_groups")) for name in chunk.metadata):
            self.violations.append(f"chunk {chunk.id} is stored without permission fields")
        owners = self.owners(chunk.text)
        if not owners:
            self.violations.append(f"chunk {chunk.id} holds no text of the site")
            return
        fields = {k: v for k, v in chunk.metadata.items() if k.startswith("allowed_") and v not in ([], ["*"])}
        leaks = [key for key, said in owners.items() if not self.site.had(key, said, rule, or_wider=True)]
        for key in leaks:
            self.violations.append(f"chunk {chunk.id} gives text of {key} to LEAK: people who never could: {fields}")
        if self.strict and not leaks and not any(self.site.had(key, said, rule) for key, said in owners.items()):
            what = f"text of {' and '.join(sorted(owners))} to fewer people than ever could read it: {fields}"
            self.violations.append(f"chunk {chunk.id} gives {what}")

    def search(self, query: str | Query, k: int, filter: Filter | None = None) -> list[Hit]:
        """The k chunks nearest to the query among those the filter admits. A chunk without its words comes last."""
        asked = words(query if isinstance(query, str) else query.text or "")
        found = [c for c in self.chunks.values() if filter is None or _admits(filter, c.metadata)]
        hits = [Hit(c.id, c.text, float(len(asked & words(c.text))), copy.deepcopy(dict(c.metadata))) for c in found]
        return sorted(hits, key=lambda h: (-h.score, h.id))[: max(k, 0)]

    def count(self, filter: Filter | None = None, limit: int | None = None) -> int:
        return sum(filter is None or _admits(filter, c.metadata) for c in self.chunks.values())

    def __len__(self) -> int:
        return len(self.chunks)

    def found(self) -> dict[str, int]:
        """Each word that is stored, and who finds it."""
        words_: dict[str, int] = defaultdict(int)
        for chunk in self.chunks.values():
            rule = stored_rule(chunk.metadata)
            for word in words(chunk.text):
                words_[word] |= rule
        return {word: rule for word, rule in words_.items() if rule}


# ---- the scenarios --------------------------------------------------------------------------------

SyncPass = Callable[[Client, FakeStore, Path], int]
"""One run of the command: the site, the store, and a folder for its state. Returns the exit code: 0 only when
everything was read and stored. An exception counts as an error, as it would end the command with one."""

FilterFor = Callable[[str, frozenset[str]], Filter]
"""The filter of a search for an account with these groups, the classes of users among them."""


@dataclass
class Report:
    """What a scenario did, to show that it was not empty."""

    passes: int = 0
    quiet: int = 0
    stops: int = 0
    failures: int = 0
    refusals: int = 0  # second passes, and passes without their state, that were rightly refused
    steps: int = 0
    changes: int = 0
    decisions: int = 0  # one user and one item, checked through a search
    readable: int = 0  # of those, the ones where the user may read the item

    def __add__(self, other: Report) -> Report:
        return Report(**{name: getattr(self, name) + getattr(other, name) for name in self.__dataclass_fields__})


class _Run:
    """One site, one store and one folder, and the passes over them."""

    def __init__(self, sync_pass: SyncPass, seed: int, folder: Path, options: Options | None, strict: bool) -> None:
        self.sync_pass = sync_pass
        self.seed = seed
        self.rng = random.Random(f"run {seed}")  # noqa: S311
        self.site = FakeSite(seed, options)
        self.strict = strict
        self.store = FakeStore(self.site, strict=strict)
        self.folder, self.kept = folder / "state", folder / "kept"
        self.folder.mkdir()
        self.filter_for: FilterFor = documented_filter
        self.report = Report()
        self.log: list[str] = []
        self.length = 150  # steps of the last whole pass: where to stop the next one
        self.error: BaseException | None = None
        self.calm = False  # the last pass was a quiet one, and nothing has changed since

    def fail(self, what: str) -> NoReturn:
        last = " | ".join(self.log[-6:])
        raise Violation(f"seed {self.seed}: {what}\n  last: {last}") from self.error

    # ---- running a pass

    def run(self, script: Script | None = None) -> tuple[int | None, Process]:
        """The exit code of one pass, or None when it was stopped."""
        process = Process(script, self._keep_disk)
        before, self.store.process, self.error = self.store.process, process, None
        self.calm = False
        code: int | None
        try:
            code = self.sync_pass(Client(self.site, process), self.store, self.folder)
            if type(code) is not int:
                raise TypeError(f"a pass returns its exit code, not {code!r}")
        except Stopped:
            code = None
        except Violation:
            raise
        except Exception as exc:
            code, self.error = 1, exc
        finally:
            self.store.process = before
        if process.endless:
            self.fail(f"a pass does not end: {process.limit} requests and writes")
        if process.stopped:
            code = None
            self._put_back_disk()
        self.report.passes += 1
        self.report.steps += process.steps
        if self.site.unknown:
            self.fail(f"a call that is not documented: {self.site.unknown[0]}")
        if self.store.violations:
            self.fail(f"criterion 2: {self.store.violations[0]} (and {len(self.store.violations) - 1} more)")
        return code, process

    def _keep_disk(self) -> None:
        """A process that ends runs no `finally`: keep its files as they are now, before Python unwinds."""
        shutil.rmtree(self.kept, ignore_errors=True)
        shutil.copytree(self.folder, self.kept, copy_function=_copy)

    def _put_back_disk(self) -> None:
        shutil.rmtree(self.folder)
        self.kept.rename(self.folder)

    # ---- passes of each kind

    def change(self, most: int) -> None:
        for _ in range(self.rng.randint(0, most)):
            if self.rng.random() < 0.3:
                story = self.site.story()
                self._log([step() for step in (*story.before, *story.steps)])
            else:
                self._log([self.site.change()])

    def _log(self, changes: list[str]) -> None:
        self.calm = False
        self.log += changes
        self.report.changes += len(changes)

    def _calm_down(self) -> None:
        """After this nothing is left to be written."""
        if not self.calm:
            self.quiet()

    def quiet(self) -> None:
        """Nothing changes and nothing fails: afterwards criterion 1 holds."""
        self.site.settle()
        self.log.append("quiet pass")
        code, process = self.run()
        self.store.strict = self.strict
        self.length = max(process.steps, 1)
        self.report.quiet += 1
        if code != 0 and self.site.closed_sources():
            return  # it says that it could not read everything
        if code != 0:
            self.fail(f"a pass ended with {code} though nothing failed: {self.error!r}")
        self.judge()
        self.calm = True

    def judge(self, excused: frozenset[str] = frozenset()) -> None:
        """Criterion 1, for every person there could be and then through a search for every user.

        Of the items in `excused`, parts may be missing, since the site said that they were gone.
        """
        wanted, found = self.site.expected(), self.store.found()
        rules = {word: rule for said, rule in wanted.values() for word in said}
        for word in sorted({*rules, *found}):
            key, right, stored = self.site.owner[word], rules.get(word, NOBODY), found.get(word, NOBODY)
            if stored & ~right:
                old = "" if word in self.site.text(key) else " that it no longer holds"
                self.fail(f"criterion 1: LEAK: text of {key}{old} is found by people who may not read it")
            if right & ~stored and key not in excused:
                self.fail(f"criterion 1: text of {key} is not found by people who may read it")
        everything = " ".join(rules)
        for user in USERS:
            groups = self.site.groups[user] | {LOGGED_IN}
            hits = self.store.search(everything or "t0q", len(self.store) + 1, self.filter_for(user, groups))
            seen = frozenset(word for hit in hits for word in words(hit.text))
            for key, (said, _) in wanted.items():
                may = self.site.may_read(user, key)
                self.report.decisions += 1
                self.report.readable += may
                if (not may and said & seen) or (may and not said <= seen and key not in excused):
                    self.fail(f"criterion 1: a search for {user} is wrong about {key}, which they may read: {may}")

    def changing(self) -> None:
        """Changes before any request and any write."""
        often = self.rng.choice([0.03, 0.1, 0.25])
        hot = ""

        def script(step: Step) -> None:
            nonlocal hot
            hot = _item(step.what) or hot
            for _ in range(3):
                if self.rng.random() < often:
                    self._log([self.site.change(hot or None)])

        self._among_changes(script)

    def telling(self) -> None:
        """While the sync reads an item, the steps of a story about it happen, close together and in their order."""
        stories = {story.item: story for story in (self.site.story() for _ in range(5))}
        for story in stories.values():
            self._log([step() for step in story.before])
        begun: list[Callable[[], str]] = []
        waiting = {item: list(story.steps) for item, story in stories.items()}
        read: set[str] = set()

        def script(step: Step) -> None:
            read.add(_item(step.what))
            for item in [i for i in waiting if i in read]:
                if self.rng.random() < 0.12:
                    begun.extend(waiting.pop(item))
            while begun and self.rng.random() < 0.8:
                self._log([begun.pop(0)()])

        self._among_changes(script)
        self._log([step() for steps in (begun, *waiting.values()) for step in steps])

    def _among_changes(self, script: Script) -> None:
        self.log.append("pass with changes in the middle")
        self.site.begin()
        try:
            self.run(script)
        finally:
            self.site.end()

    def _work(self) -> Callable[[], str] | None:
        """Gives the next pass something to write. Returns how to take it back, if there is a way."""
        keys = [key for key in self.site.expected() if not key.startswith("comment/")]
        way = self.rng.randrange(4)
        if way == 0 or not keys:
            self._log([self.site.create()])
            return None
        key = self.rng.choice(keys)
        if way == 1:
            self._log([self.site.grow(key)])
            return None
        self._log([f"hide {key}"])
        return self.site.hide(key)

    def _aim(self, *kinds: str) -> Callable[[Step], bool]:
        """Chooses a step: any one, or one of the first writes or requests for lists, which are few among all."""
        kind = self.rng.choice(kinds)
        left = self.rng.randint(1, self.length if kind == "any" else 4)

        def hit(step: Step) -> bool:
            nonlocal left
            if kind == "any" or (step.writes if kind == "write" else _is_list(step.what)):
                left -= 1
                return left == 0
            return False

        return hit

    def stop(self, number: int | None = None, *, after: bool | None = None) -> None:
        """Criterion 3: the process ends at one step. What it was writing then often goes away, or comes back."""
        back = None
        if number is None:
            self._calm_down()
            back = self._work()
            hit = self._aim("any", "write", "write")
        else:
            hit = partial(_numbered, number)
        after = self.rng.random() < 0.5 if after is None else after

        def script(step: Step) -> str | None:
            if not hit(step):
                return None
            self.log.append(f"stopped at step {step.number}, {step.kind} {step.what}{' after the write' * after}")
            return "stop-after" if after and step.writes else "stop"

        code, process = self.run(script)
        if code is not None:
            return
        self.report.stops += 1
        last = process.last
        if back is not None:
            self._log([back()] if self.rng.random() < 0.5 else [])
        elif last is not None and last.writes:
            chunk = self.store.chunks.get(last.what)
            for key in self.store.owners(chunk.text) if chunk is not None else ():
                self._log([self.site.remove(key)])

    def failing(self, number: int | None = None, outcome: str | None = None, *, stubborn: bool | None = None) -> None:
        """Criterion 4: one request or write fails, once or whenever it is tried again."""
        back = None
        if number is None:
            self._calm_down()
            if self.rng.random() < 0.5:
                self._relocate()
                hit = self._aim("any", "list", "list")
            else:
                back = self._work()
                hit = self._aim("any", "any", "write")
        else:
            hit = partial(_numbered, number)
        stubborn = self.rng.random() < 0.5 if stubborn is None else stubborn
        failed: list[Step] = []
        chosen: list[str] = []

        def script(step: Step) -> str | None:
            again = stubborn and failed and (step.kind, step.what) == (failed[0].kind, failed[0].what)
            if not hit(step) and not again:
                return None
            if not failed:
                chosen.append(self.rng.choice(["refused", "lost"]) if step.writes else outcome or self._outcome())
                self.store.strict = self.strict and chosen[0] != "404"
                self.log.append(f"step {step.number}, {step.kind} {step.what}: {chosen[0]}{', each time' * stubborn}")
            failed.append(step)
            return chosen[0]

        self.site.settle()
        before = self.store.found()
        code, _ = self.run(script)
        if not failed:
            self.judge()
            return
        self.report.failures += 1
        excused = self.site.excused(failed[0].what) if chosen[0] == "404" else None
        if code == 0:  # it tried again, or it was told that something is gone
            self.judge(excused or frozenset())
        elif not failed[0].writes:
            self._nothing_removed(before, excused or frozenset())
        if back is not None and self.rng.random() < 0.5:
            self._log([back()])

    def _relocate(self) -> None:
        """An item goes to another source, whose list an error can hit."""
        keys = [key for key in self.site.expected() if key.startswith(("page", "issue"))]
        self._log([self.site.relocate(self.rng.choice(keys))] if keys else [])

    def _outcome(self) -> str:
        return self.rng.choice(_FAILURES)

    def _nothing_removed(self, before: dict[str, int], excused: frozenset[str]) -> None:
        """Whoever found an item before a failed pass, and may still read it, finds it after the pass."""

        def by_item(found: dict[str, int]) -> dict[str, int]:
            items: dict[str, int] = defaultdict(int)
            for word, rule in found.items():
                items[self.site.owner[word]] |= rule
            return items

        old, new = by_item(before), by_item(self.store.found())
        for key, (said, rule) in self.site.expected().items():
            if said and key not in excused and old.get(key, NOBODY) & rule & ~new.get(key, NOBODY):
                self.fail(f"criterion 4: an error removed {key}")

    def twice(self) -> None:
        """A second pass starts in the middle of the first. It has to refuse, without waiting and without writing."""
        number = self.rng.randrange(self.length)
        self.log.append(f"second pass at step {number}")
        second: list[tuple[int | None, int]] = []

        def script(step: Step) -> None:
            if step.number == number:
                code, process = self.run()
                second.append((code, process.writes))
                self.error = None

        self.site.settle()
        code, _ = self.run(script)
        for other, writes in second:
            if other == 0 or writes:
                self.fail(f"a second pass at the same time ended with {other} after {writes} writes")
            self.report.refusals += 1
        if code != 0 and not self.site.closed_sources():
            self.fail(f"a pass ended with {code} because another was started: {self.error!r}")
        if code == 0:
            self.judge()

    def without_state(self) -> None:
        """The state is lost: rule 6 says that the command refuses a store that holds chunks."""
        if not len(self.store):
            return
        self.log.append("pass without its state")
        self._keep_disk()
        shutil.rmtree(self.folder)
        self.folder.mkdir()
        code, process = self.run()
        if code == 0 or process.writes:
            self.fail(f"rule 6: without its state a pass ended with {code} after {process.writes} writes")
        self.report.refusals += 1
        self._put_back_disk()


def _copy(source: str, target: str) -> None:
    with contextlib.suppress(PermissionError):  # Windows lets nobody read a file that is locked, and it holds nothing
        shutil.copyfile(source, target)


def _item(what: str) -> str:
    """The item that a path of the API names, or nothing."""
    parts = what.split("/")
    for name, number in itertools.pairwise(parts):
        if number.isdigit() and (name in _SEGMENTS or name == "issue"):
            return f"{_SEGMENTS.get(name, name)}/{number}"
    return ""


def _is_list(what: str) -> bool:
    """Whether a path is that of a list of pages or issues."""
    return what.endswith(("/pages", "/blogposts", "/search/jql"))


def _numbered(number: int, step: Step) -> bool:
    return step.number == number


def run_scenario(
    sync_pass: SyncPass,
    seed: int,
    *,
    passes: int = 10,
    options: Options | None = None,
    filter_for: FilterFor = documented_filter,
    strict: bool = True,
) -> Report:
    """At least `passes` passes over one random site. Raises `Violation` for the first criterion that is broken.

    Between the passes the site changes. Of the passes, some are quiet, and after those criterion 1 is checked.
    In others the site changes in the middle, one step fails, the process ends, a second pass starts, or the
    state is lost. Criterion 2 is checked after every write. `filter_for` gives the filter of a search, to judge
    the real authorizer too. `strict=False` accepts chunks that fewer people can read than the item ever allowed.
    """
    with tempfile.TemporaryDirectory() as folder:
        run = _Run(sync_pass, seed, Path(folder), options, strict)
        run.filter_for = filter_for
        rough = [run.telling] * 4 + [run.failing] * 4 + [run.stop] * 4 + [run.changing, run.twice, run.without_state]
        quiet = True
        while run.report.passes < passes or not quiet:
            # Three times in four a rough pass is followed by a quiet one; else by another rough one.
            quiet = run.report.passes == 0 or (run.rng.random() < (0.1 if quiet else 0.75))
            chosen = run.quiet if quiet else run.rng.choice(rough)
            if chosen not in (run.failing, run.stop):  # these two choose what there is to do
                run.change(4)
            chosen()
        return run.report


def at_every_step(
    sync_pass: SyncPass,
    seed: int,
    outcome: str,
    *,
    every: int = 1,
    options: Options | None = None,
    filter_for: FilterFor = documented_filter,
    strict: bool = True,
) -> Report:
    """One pass with work to do, again and again: at each of its steps in turn the process ends, or the step fails.

    `outcome` is "stop" (criterion 3: before each step, and after each write too) or a request's failure, such as
    "500" (criterion 4). Each time a quiet pass follows, after which criterion 1 holds. `every=7` takes one step in
    seven, starting at a place that the seed gives.
    """
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        first = _Run(sync_pass, seed, folder, options, strict)
        first.filter_for = filter_for
        first.quiet()
        for _ in range(3):
            first.change(4)
            first._work()
        saved = folder / "saved"
        shutil.copytree(first.folder, saved)
        kinds: list[Step] = []

        def again(number: int) -> _Run:
            shutil.rmtree(first.folder)
            shutil.copytree(saved, first.folder)
            run = copy.copy(first)
            run.store = copy.deepcopy(first.store)  # and its site, which the copy refers to
            run.site = run.store.site
            run.rng = random.Random(f"step {seed} {number}")  # noqa: S311
            run.log = list(first.log)
            return run

        rehearsal = again(-1)
        rehearsal.site.settle()
        rehearsal.run(kinds.append)
        rehearsal.judge()
        for step in kinds[seed % every :: every]:
            for after in (False, True) if outcome == "stop" and step.writes else (False,):
                run = again(step.number)
                if outcome == "stop":
                    run.site.settle()
                    run.stop(step.number, after=after)
                    run.change(1)
                elif not step.writes:
                    run.failing(step.number, outcome, stubborn=bool(step.number % 2))
                else:
                    run.failing(step.number)
                run.quiet()
        return first.report
