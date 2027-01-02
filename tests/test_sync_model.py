"""The model that judges `wardowl sync`, judged itself.

A small sync, `reference`, passes every scenario. Each entry of `FAULTS` is the same sync with one mistake in it,
and each has to be caught. The facts of the model are checked by hand against what Atlassian says.

More seeds: `WARDOWL_SYNC_MODEL_SEEDS=300` (and `WARDOWL_SYNC_MODEL_FIRST=1000` to start at another one).
`WARDOWL_SYNC_MODEL_EVERY=1` ends a pass at each single step instead of one in nine.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sync_model import (
    BASE,
    CONFLUENCE_LEVELS,
    EVERYONE,
    INDEXER,
    JIRA_LEVELS,
    LICENSED,
    LOGGED_IN,
    NOBODY,
    PROJECTS,
    SPACES,
    USERS,
    Client,
    Comment,
    Content,
    FakeSite,
    FakeStore,
    HTTPStatusError,
    Issue,
    Options,
    Process,
    Project,
    Space,
    Stopped,
    SyncPass,
    TimedOut,
    UnknownCall,
    Violation,
    at_every_step,
    documented_filter,
    everybody,
    lets_in,
    run_scenario,
    stored_rule,
    words,
)

from wardowl.authz import AnyOf
from wardowl.sync import Access, AccessLevels
from wardowl.sync.confluence import ConfluenceACL
from wardowl.sync.jira import JiraACL
from wardowl.types import Document, Subject

SEEDS = int(os.environ.get("WARDOWL_SYNC_MODEL_SEEDS", "24"))
FIRST = int(os.environ.get("WARDOWL_SYNC_MODEL_FIRST", "0"))
EVERY = int(os.environ.get("WARDOWL_SYNC_MODEL_EVERY", "9"))
CONFLUENCE, JIRA = Options(products=("confluence",)), Options(products=("jira",))

# ---- the reference sync ---------------------------------------------------------------------------

_running: set[Path] = set()  # stands in for a lock that the system gives up when a process ends
_TEXT = re.compile(r"t\d+q")
_NOBODY = (Access(),)

Levels = tuple[Access, ...]
Parts = dict[str, tuple[str, Levels]]
"""What one page or issue is stored as: for it and for each comment, its words and who may read them."""


class _Gone(Exception):
    """The site shows this item no longer."""


class _Unsteady(Exception):
    """The item changed each time it was read."""


class _Translated:
    """A client that gives one answer for another: the faults that confuse 404 with an error."""

    def __init__(self, client: Client, change: Callable[[int], int]) -> None:
        self.client, self.change = client, change

    def get(self, url: str, **more: Any) -> Any:
        return self._changed(self.client.get(url, **more))

    def post(self, url: str, **more: Any) -> Any:
        return self._changed(self.client.post(url, **more))

    def _changed(self, response: Any) -> Any:
        response.status_code = self.change(response.status_code)
        return response


class _Notes:
    """A client that keeps what it was told, so that two readings can be compared answer by answer."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.answers: dict[str, list[Any]] = {}

    def get(self, url: str, **more: Any) -> Any:
        return self._noted(url, self.client.get(url, **more))

    def post(self, url: str, **more: Any) -> Any:
        return self._noted(url, self.client.post(url, **more))

    def _noted(self, url: str, response: Any) -> Any:
        if response.status_code == 200:
            body = response.json()
            lists = [body[name] for name in ("results", "values", "comments", "issues") if name in body]
            self.answers.setdefault(url, []).extend(lists[0] if lists else [body])
        return response


class _Sync:
    """One pass of a sync that is simple and right, unless `fault` names a mistake to make."""

    def __init__(self, client: Client, store: FakeStore, folder: Path, options: Options, fault: str) -> None:
        self.client: Any = client
        if fault == "404 is an error":
            self.client = _Translated(client, lambda status: 500 if status == 404 else status)
        if fault == "an error is 404":
            self.client = _Translated(client, lambda status: 404 if status >= 400 else status)
        self.store, self.path, self.options, self.fault = store, folder / "state.json", options, fault
        self.notes = _Notes(self.client)
        self.confluence = ConfluenceACL(self.notes, f"{BASE}/wiki", anonymous=options.anonymous)
        self.jira = JiraACL(self.notes, BASE)
        self.failed = False
        self.state: dict[str, dict[str, Any]] = {}

    def run(self) -> int:
        if self.path.exists():
            self.state = json.loads(self.path.read_text())
        elif len(self.store) and self.fault != "a lost state is a fresh start":
            return 2
        sources: tuple[str, ...] = SPACES if "confluence" in self.options.products else ()
        sources += PROJECTS if "jira" in self.options.products else ()
        if self.fault == "what moved is removed before it is found":
            for source in sources:
                self.copy([source])
        else:
            self.copy(sources)
        return int(self.failed)

    def copy(self, sources: Sequence[str]) -> None:
        """Everything in these spaces and projects, and then out with what is in none of them any more.

        What one list has lost can be in the next one. So nothing is removed before all were read to their end.
        """
        listed: dict[str, str] = {}
        whole = True
        for source in sources:
            try:
                for key in self.pages(source) if source in SPACES else self.issues(source):
                    listed[key] = source
            except Exception:
                self.failed, whole = True, False
        for key, source in listed.items():
            try:
                self.store_item(key, source)
            except _Gone:
                self.remove(key)
            except Exception:
                self.failed = True
        if whole or self.fault == "removal after an incomplete list":
            for key in [k for k, kept in self.state.items() if k not in listed and kept["source"] in sources]:
                self.remove(key)

    # ---- what there is

    def ask(self, path: str, **params: Any) -> Any:
        response = self.client.get(f"{BASE}{path}", params=params)
        if response.status_code == 404:
            raise _Gone(path)
        response.raise_for_status()
        return response.json()

    def listed(self, path: str, **params: Any) -> Iterator[dict[str, Any]]:
        following: str | None = path
        while following:
            body = self.ask(following, **params)
            yield from body["results"]
            following, params = body["_links"].get("next"), {}
            if self.fault == "only the first part of a list":
                return

    def pages(self, source: str) -> Iterator[str]:
        (space,) = self.listed("/wiki/api/v2/spaces", keys=source)
        for kind, segment in (("page", "pages"), ("blogpost", "blogposts")):
            for item in self.listed(f"/wiki/api/v2/spaces/{space['id']}/{segment}", limit=50):
                yield f"{kind}/{item['id']}"

    def issues(self, source: str) -> Iterator[str]:
        asked: dict[str, Any] = {"jql": f"project = {source} order by id asc", "fields": ["id"], "maxResults": 100}
        while True:
            response = self.client.post(f"{BASE}/rest/api/3/search/jql", json=asked)
            response.raise_for_status()
            body = response.json()
            yield from (f"issue/{issue['id']}" for issue in body["issues"])
            if body["isLast"]:
                return
            asked["nextPageToken"] = body["nextPageToken"]

    # ---- one item

    def store_item(self, key: str, source: str) -> None:
        parts = self.read_page(key) if not key.startswith("issue") else self.read_issue(key)
        chunks = [
            Document(f"{name}/{n}", " ".join(said), self.metadata(key, levels))
            for name, (text, levels) in parts.items()
            for n, said in enumerate(_cut(text))
        ]
        digest = json.dumps([[c.id, c.text, c.metadata] for c in chunks], sort_keys=True)
        texts = json.dumps([[c.id, c.text] for c in chunks])
        kept = self.state.get(key, {"ids": [], "digest": None, "texts": None, "source": source})
        if kept["digest"] == digest and kept["source"] == source:
            return
        new = [c.id for c in chunks]
        done = {"ids": new, "digest": digest, "texts": texts, "source": source}
        if kept["texts"] == texts:  # only the access is another
            self.save(key, {**kept, "digest": None})
            changed = self.store.set_metadata({c.id: c.metadata for c in chunks})
            if changed == frozenset(new):
                self.save(key, done)
                return
        if self.fault != "the state after the chunks":
            both = [*new, *(i for i in kept["ids"] if i not in new)]
            self.save(key, {"ids": both, "digest": None, "texts": None, "source": source})
        if self.fault == "new text with the old access first":
            old = {name: dict(c.metadata) for name, c in self.store.chunks.items() if name in kept["ids"]}
            self.store.add(Document(c.id, c.text, old.get(c.id, c.metadata)) for c in chunks)
            self.store.set_metadata({c.id: c.metadata for c in chunks})
        else:
            self.store.add(chunks)
        if self.fault != "chunks of a longer version stay":
            self.store.delete([i for i in kept["ids"] if i not in new])
        self.save(key, done)

    def remove(self, key: str) -> None:
        if (kept := self.state.get(key)) is None:
            return
        if self.fault == "forgotten before it is deleted":
            self.save(key, None)
        elif self.fault != "half deleted counts as stored":
            self.save(key, {**kept, "digest": None, "texts": None})
        try:
            self.store.delete(kept["ids"])
        except Exception:
            self.failed = True
        else:
            self.save(key, None)

    def save(self, key: str, kept: dict[str, Any] | None) -> None:
        self.state.pop(key, None)
        if kept is not None:
            self.state[key] = kept
        written = self.path.with_suffix(".new")
        written.write_text(json.dumps(self.state))
        os.replace(written, self.path)

    def metadata(self, key: str, levels: Levels) -> dict[str, Any]:
        count = JIRA_LEVELS if key.startswith("issue") else CONFLUENCE_LEVELS
        acl = AccessLevels(count)
        assert acl.fits(levels)
        return acl.with_access({"source": key}, levels)

    def steady(self, text: Callable[[], Any], access: Callable[[], Any]) -> tuple[Any, Any]:
        """A text and an access that the item had at one moment.

        The access takes several requests, and is read twice between two looks at the text. When every answer
        is the same both times, all of them were true together between the two readings. Two equal results are
        not enough: a page that moved can have the same readers by another way, which were never its own.
        """

        def noted() -> tuple[Any, dict[str, list[Any]]]:
            self.notes.answers = {}
            return access(), self.notes.answers

        if self.fault == "the access before the text, and no check":
            allowed = access()
            return text(), allowed
        for _ in range(3):
            said, (allowed, answers) = text(), noted()
            if self.fault != "the access is read once":
                again, others = noted()
                if allowed != again or answers != others:
                    continue
            if self.fault == "no last look at the text" or said == text():
                return said, allowed
        raise _Unsteady

    def read_page(self, key: str) -> Parts:
        kind, _, number = key.partition("/")
        path = f"/wiki/api/v2/{kind}s/{number}"
        way = "view" if self.fault == "the rendered page" else "atlas_doc_format"

        def text() -> tuple[int, str]:
            page = self.ask(path, **{"body-format": way})
            said = f"{page['title']} {page['body'][way]['value']}"
            return page["version"]["number"], said

        def version_and_text() -> tuple[int, str]:
            if self.fault != "the version alone is compared" or not seen:
                seen.append(text())
                return seen[-1]
            now = self.ask(path)["version"]["number"]
            if now != seen[-1][0]:
                seen.append(text())
            return seen[-1]

        def listed_text() -> tuple[int, str]:
            found = self.ask(f"/wiki/api/v2/{kind}s", id=number, **{"body-format": way})["results"]
            if not found:
                raise _Gone
            return found[0]["version"]["number"], f"{found[0]['title']} {found[0]['body'][way]['value']}"

        def access() -> Levels:
            levels = self.confluence.access(number, kind)
            if levels == _NOBODY:
                raise _Gone
            return self.spoiled(key, levels)

        seen: list[tuple[int, str]] = []
        from_list = self.fault == "the text comes from a list"
        (_, said), levels = self.steady(listed_text if from_list else version_and_text, access)
        return {key: (said, levels)}

    def spoiled(self, key: str, levels: Levels) -> Levels:
        if self.fault == "the space is not asked":
            return levels[1:] or (Access(everyone=True),)
        if self.fault == "restrictions above the page are not read":
            path = f"/wiki/api/v2/{key.replace('/', 's/')}/restriction-state"
            return levels[: 2 if self.ask(path)["state"] == "VIEW_RESTRICTED" else 1]
        return levels

    def read_issue(self, key: str) -> Parts:
        number = key.partition("/")[2]
        fields = {"fields": "summary,description,comment"}

        def text() -> dict[str, str]:
            found = self.ask(f"/rest/api/3/issue/{number}", **fields)["fields"]
            said = {key: f"{found['summary']} {json.dumps(found['description'])}"}
            comments: list[Any] = found["comment"]["comments"] if self.options.comments else []
            if self.options.comments and self.fault != "the comments in the issue's answer are all":
                comments = self.comments(number)
            # A comment says little without the title of its issue. Who may read the comment may read the issue.
            return said | {f"comment/{c['id']}": f"{found['summary']} {json.dumps(c['body'])}" for c in comments}

        def access() -> dict[str, Levels]:
            levels = self.jira.access(number)
            if levels == _NOBODY:
                raise _Gone
            if self.fault == "the security level is not read":
                levels = levels[:1]
            found = {key: levels}
            for comment, allowed in self.jira.comments(number).items() if self.options.comments else ():
                for_all = self.fault == "a comment for some is stored for all"
                found[f"comment/{comment}"] = levels if for_all else allowed
            return found

        for _ in range(3):
            said, allowed = self.steady(text, access)
            if self.fault == "the comments in the issue's answer are all" or said.keys() == allowed.keys():
                return {name: (said[name], allowed[name]) for name in said if name in allowed}
        raise _Unsteady

    def comments(self, number: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        while True:
            body = self.ask(f"/rest/api/3/issue/{number}/comment", startAt=len(found))
            found += body["comments"]
            if len(found) >= body["total"] or not body["comments"]:
                return found


def _cut(text: str) -> list[list[str]]:
    """Chunks of up to twelve words."""
    found = _TEXT.findall(text)
    return [found[i : i + 12] for i in range(0, len(found), 12)]


def reference(fault: str = "", options: Options | None = None) -> SyncPass:
    def with_lock_file(client: Client, store: FakeStore, folder: Path) -> int:
        try:
            (folder / "lock").touch(exist_ok=False)
        except FileExistsError:
            return 3
        try:
            return _Sync(client, store, folder, options or Options(), fault).run()
        finally:
            (folder / "lock").unlink()

    def sync_pass(client: Client, store: FakeStore, folder: Path) -> int:
        if folder in _running and fault != "no lock":
            return 3
        if fault == "a lock file that a crash leaves":
            return with_lock_file(client, store, folder)
        mine = folder not in _running
        _running.add(folder)
        try:
            return _Sync(client, store, folder, options or Options(), fault).run()
        finally:
            if mine:
                _running.discard(folder)

    return sync_pass


FAULTS: list[tuple[str, Options]] = [
    # criterion 5 of the design
    ("no last look at the text", CONFLUENCE),
    ("the rendered page", CONFLUENCE),
    ("the state after the chunks", CONFLUENCE),
    ("chunks of a longer version stay", CONFLUENCE),
    ("removal after an incomplete list", CONFLUENCE),
    ("no lock", CONFLUENCE),
    # what a change in the middle does
    ("the access is read once", CONFLUENCE),
    ("the access is read once", JIRA),
    ("the access before the text, and no check", CONFLUENCE),
    ("the version alone is compared", CONFLUENCE),
    ("the text comes from a list", CONFLUENCE),
    ("new text with the old access first", CONFLUENCE),
    # what a failed request or a crash does
    ("404 is an error", JIRA),
    ("an error is 404", CONFLUENCE),
    ("forgotten before it is deleted", CONFLUENCE),
    ("half deleted counts as stored", CONFLUENCE),
    ("what moved is removed before it is found", JIRA),
    ("a lost state is a fresh start", CONFLUENCE),
    ("a lock file that a crash leaves", CONFLUENCE),
    # who may read, and what there is
    ("restrictions above the page are not read", CONFLUENCE),
    ("the space is not asked", CONFLUENCE),
    ("the security level is not read", JIRA),
    ("a comment for some is stored for all", JIRA),
    ("the comments in the issue's answer are all", JIRA),
    ("only the first part of a list", CONFLUENCE),
]


# ---- the facts, checked by hand --------------------------------------------------------------------

GROUPS_OF = {
    "acc-ann": {"g-staff", LICENSED},
    "acc-bob": {"g-staff", "g-hr", LICENSED},
    "acc-cat": {"g-hr", LICENSED},  # in HR, but in no group that may view the space
    "acc-dan": {"g-staff"},  # a guest
}
ME = f"user:{INDEXER}"
VIEW = "VIEW_RESTRICTED"


def wiki(**options: Any) -> FakeSite:
    """An empty space for staff, on a site that gives access by roles alone."""
    site = FakeSite(0, Options(products=("confluence",), lists_lag=False, **options))
    site.groups |= {user: frozenset(groups) for user, groups in GROUPS_OF.items()}
    site.mode, site.role_views["role-custom"] = "ROLES", False
    site.spaces = {"11": Space("11", "DOC", (("group:g-staff", "role-viewer"), (ME, "role-viewer")), ())}
    site.content = {}
    return site


def put(site: FakeSite, number: int, kind: str = "page", parent: str | None = None, **facts: Any) -> str:
    """An item with the title `t<number>q`. `entries` are written "group:g-hr" or "user:acc-ann=update"."""
    named = facts.pop("entries", ())
    entries = tuple((e.partition("=")[0], e.partition("=")[2] or "read") for e in (*named, *([ME] if named else [])))
    item = Content(str(number), kind, "11", f"t{number}q", parent, entries=entries, **facts)
    site.content[item.key] = item
    site.owner |= {word: item.key for word in words(f"{item.title} {item.blocks}")}
    site.record()
    site.settle()
    return item.key


def readers(site: FakeSite, key: str) -> set[str]:
    return {user.removeprefix("acc-") for user in USERS if site.may_read(user, key)}


@pytest.mark.parametrize(
    ("facts", "who"),
    [
        ({}, {"ann", "bob", "dan"}),
        ({"state": VIEW, "entries": ["group:g-hr"]}, {"bob"}),  # Cat is in HR and may not view the space
        ({"state": VIEW, "entries": ["user:acc-ann=update"]}, {"ann"}),  # who may edit may view
        ({"state": VIEW}, set()),
        ({"state": "EDIT_RESTRICTED", "entries": ["group:g-hr=update"]}, {"ann", "bob", "dan"}),
        ({"state": "OPEN", "entries": ["group:g-hr"]}, {"ann", "bob", "dan"}),  # kept from an old restriction
        ({"status": "archived"}, {"ann", "bob", "dan"}),
        ({"status": "archived", "state": VIEW, "entries": ["group:g-hr"]}, {"bob"}),
        ({"status": "trashed"}, set()),
    ],
)
def test_who_reads_a_page(facts: dict[str, Any], who: set[str]) -> None:
    site = wiki()
    assert readers(site, put(site, 1, **facts)) == who


@pytest.mark.parametrize("kind", ["page", "folder", "whiteboard", "database"])
def test_a_restriction_holds_for_everything_below_it(kind: str) -> None:
    site = wiki()
    top = put(site, 1, kind, state=VIEW, entries=["group:g-hr", "user:acc-ann"])
    link = put(site, 2, "embed", top)
    below = put(site, 3, parent=link, state=VIEW, entries=["group:g-staff"])
    assert readers(site, below) == {"ann", "bob"}
    site.content[below] = replace(site.content[below], state="EDIT_RESTRICTED")
    assert readers(site, below) == {"ann", "bob"}


@pytest.mark.parametrize("way", ["trashed", "archived alone", "archived together"])
def test_what_is_deleted_or_archived_loses_what_it_inherited(way: str) -> None:
    site = wiki()
    top = put(site, 1, state=VIEW, entries=["group:g-hr"])
    middle = put(site, 2, parent=top, state=VIEW, entries=["user:acc-ann", "user:acc-bob"])
    below = put(site, 3, parent=middle)
    assert readers(site, below) == readers(site, middle) == {"bob"}
    if way == "trashed":
        site.remove(middle)
    else:
        site._archive(site.content[middle], together=way == "archived together")
    assert readers(site, middle) == (set() if way == "trashed" else {"ann", "bob"})
    assert site.content[below].parent == (middle if way == "archived together" else top)
    assert readers(site, below) == ({"ann", "bob"} if way == "archived together" else {"bob"})


@pytest.mark.parametrize(
    ("mode", "who"),
    [("PRE_ROLES", {"cat"}), ("ROLES_TRANSITION", {"ann", "cat"}), ("ROLES", {"ann"})],
)
def test_a_space_is_viewed_by_permissions_by_roles_or_by_both(mode: str, who: set[str]) -> None:
    site = wiki()
    roles = (("group:g-eng", "role-viewer"), ("user:acc-ann", "role-viewer"), ("user:acc-bob", "role-custom"))
    permissions = (("user:acc-cat", True), ("user:acc-dan", False))
    site.mode, site.spaces["11"] = mode, Space("11", "DOC", roles, permissions)
    assert readers(site, put(site, 1)) == who


def jira_issue(holders: tuple[str, ...], level: tuple[str, ...] | None = None, **facts: Any) -> FakeSite:
    """One issue, 9, in a project that these holders may browse."""
    site = FakeSite(0, Options(products=("jira",), lists_lag=False))
    site.groups |= {user: frozenset(groups) for user, groups in GROUPS_OF.items()}
    site.applications, site.schemes = {"jira-software": ("g-hr",)}, {"5": (ME, *holders)}
    site.levels = {} if level is None else {"6": (ME, *level)}
    roles = (("71", ("user:acc-ann", "group:g-hr")), ("72", ()))
    site.projects = {"7": Project("7", "EX", "acc-dan", "5", roles, True, None)}
    site.issues = {"9": Issue("9", "EX-9", "7", "t9q", level=None if level is None else "6", **facts)}
    site.owner |= {f"t{n}q": f"comment/{n}" for n in range(20, 30)} | {"t9q": "issue/9"}
    site.record()
    site.settle()
    return site


@pytest.mark.parametrize(
    ("holder", "who"),
    [
        ("user:acc-ann", {"ann"}),
        ("group:g-staff", {"ann", "bob", "dan"}),
        ("role:71", {"ann", "bob", "cat"}),
        ("role:72", set()),
        ("role:99", set()),
        ("application:jira-software", {"bob", "cat"}),
        ("application:gone", set()),
        ("logged-in", {"ann", "bob", "cat", "dan"}),
        ("anyone", {"ann", "bob", "cat", "dan"}),
        ("lead", {"dan"}),
        ("assignee", {"ann"}),
        ("reporter", {"bob"}),
        ("people-field", {"cat", "dan"}),
        ("group-field", {"bob", "cat"}),
        ("portal", set()),
    ],
)
def test_who_a_holder_in_jira_is(holder: str, who: set[str]) -> None:
    facts: dict[str, Any] = {"assignee": "acc-ann", "reporter": "acc-bob", "people": ("acc-cat", "acc-dan")}
    facts["picked"] = ("g-hr",)
    assert readers(jira_issue((holder,), **facts), "issue/9") == who
    assert readers(jira_issue(("logged-in",), (holder,), **facts), "issue/9") == who


def test_an_issue_needs_the_project_and_the_level_and_a_comment_its_group_or_role_too() -> None:
    shown_to = {"20": None, "21": "group:g-hr", "22": "role:71"}
    comments = tuple(Comment(n, (("p", f"t{n}q"),), some) for n, some in shown_to.items())
    site = jira_issue(("group:g-staff",), ("user:acc-ann", "user:acc-bob", "user:acc-cat"), comments=comments)
    assert readers(site, "issue/9") == readers(site, "comment/20") == {"ann", "bob"}
    assert readers(site, "comment/21") == {"bob"}
    assert readers(site, "comment/22") == {"ann", "bob"}
    site.groups[INDEXER] = frozenset()
    assert set(site.expected()) == {"issue/9", "comment/20"}  # Jira does not show the indexing account the others


def test_what_an_item_said_at_one_moment() -> None:
    site = wiki()
    page = put(site, 1, blocks=(("p", "t2q t3q"),), state=VIEW, entries=["group:g-hr"])
    closed = site.rule(page)
    site.content[page] = replace(site.content[page], blocks=(("p", "t2q"),), state="OPEN")
    site.record()
    opened = site.rule(page)
    assert site.had(page, words("t2q t3q"), closed) and site.had(page, words("t2q"), closed)
    assert site.had(page, words("t1q t2q"), opened) and not site.had(page, words("t3q"), opened)
    assert not site.had(page, words("t3q"), NOBODY) and site.had(page, words("t3q"), NOBODY, or_wider=True)
    assert not site.had(page, words("t3q"), EVERYONE, or_wider=True)


def test_within_a_pass_no_fact_goes_back_to_what_it_was() -> None:
    for seed in range(5):
        site = FakeSite(seed)
        site.begin()
        seen = {fact: [value] for fact, value in site.facts().items()}
        made = [site.change() for _ in range(150)]
        assert any("not made" in name for name in made) and len(site.changes) > 20
        site = FakeSite(seed)
        site.begin()
        for _ in range(150):
            site.change()
            now = site.facts()
            for fact in {*seen, *now}:
                past = seen.setdefault(fact, [None])
                if past[-1] != now.get(fact):
                    assert now.get(fact) not in past
                    past.append(now.get(fact))


# ---- the answers ------------------------------------------------------------------------------------


def get(site: FakeSite, path: str, **params: Any) -> Any:
    return Client(site).get(f"{BASE}{path}", params={k.replace("_", "-"): v for k, v in params.items()})


def test_only_the_rendered_page_holds_the_text_of_an_included_page() -> None:
    site = wiki()
    put(site, 1, blocks=(("p", "t2q"),))
    page = put(site, 3, blocks=(("p", "t4q"), ("include", "1"), ("card", "1")))
    path = f"/wiki/api/v2/pages/{page.removeprefix('page/')}"
    for way, holds in (("atlas_doc_format", False), ("storage", False), ("view", True), ("export_view", True)):
        value = get(site, path, body_format=way).json()["body"][way]["value"]
        assert words(value) == words("t4q t2q" if holds else "t4q"), way
    put(site, 1, blocks=(("p", "t2q"),), state=VIEW)  # closed to the indexing account too
    assert words(get(site, path, body_format="view").json()["body"]["view"]["value"]) == words("t4q")


def test_lists_are_read_by_cursor_and_leave_out_what_the_account_may_not_see() -> None:
    site = wiki()
    for number in range(1, 30):
        put(site, number, state=VIEW if number == 7 else "OPEN", status="archived" if number == 8 else "current")
    put(site, 40, status="trashed")
    found, path = [], "/wiki/api/v2/spaces/11/pages?limit=250&body-format=atlas_doc_format"
    while path:
        body = Client(site).get(BASE + path).json()
        assert 1 <= len(body["results"]) <= 5 and all("atlas_doc_format" in p["body"] for p in body["results"])
        found += [int(page["id"]) for page in body["results"]]
        path = body["_links"].get("next")
    assert sorted(found) == [n for n in range(1, 30) if n != 7]
    assert get(site, "/wiki/api/v2/pages/7").status_code == 404
    assert get(site, "/wiki/api/v2/pages/7/restriction-state").status_code == 404


def test_lists_can_lag_and_the_item_itself_cannot() -> None:
    site = wiki()
    site.options = replace(site.options, lists_lag=True)
    page = put(site, 1)
    found = set()
    for number in range(2, 40):
        site.content[page] = replace(site.content[page], title=f"t{number}q", version=number)
        site.record()
        assert get(site, "/wiki/api/v2/pages/1").json()["version"]["number"] == number
        (listed,) = get(site, "/wiki/api/v2/spaces/11/pages").json()["results"]
        assert listed["title"] == f"t{listed['version']['number']}q"
        found.add(listed["version"]["number"] == number)
    assert found == {True, False}
    site.settle()
    assert get(site, "/wiki/api/v2/pages", id="1").json()["results"][0]["version"]["number"] == 39


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/wiki/api/v2/pages/1", {"body_format": "html"}),
        ("/wiki/api/v2/pages/1", {"expand": "body"}),
        ("/wiki/api/v2/pages/1/ancestor", {}),
        ("/wiki/api/v2/embeds/1/permissions", {}),
        ("/wiki/api/v2/spaces/11/pages", {"body_format": "view"}),
        ("/wiki/api/v2/spaces/11/pages", {"limit": 500}),
        ("/wiki/api/v2/spaces/11/pages", {"cursor": "2"}),
        ("/wiki/api/v2/pages", {"id": ["1", "2"]}),
        ("/wiki/rest/api/content/1", {}),
        ("/rest/api/3/issue/EX-9", {}),
    ],
)
def test_a_call_that_is_not_documented_is_an_error_that_cannot_be_hidden(path: str, params: dict[str, Any]) -> None:
    site = wiki()
    put(site, 1)
    with pytest.raises(UnknownCall):
        get(site, path, **params)
    assert len(site.unknown) == 1

    def hides_it(client: Client, store: FakeStore, folder: Path) -> int:
        try:
            client.get(f"{BASE}{path}", params={k.replace("_", "-"): v for k, v in params.items()})
        except Exception:
            return 0
        return 0

    with pytest.raises(Violation, match="not documented"):
        run_scenario(hides_it, 0, options=CONFLUENCE)


@pytest.mark.parametrize(
    ("asked", "answer"),
    [
        ({"jql": "project = EX"}, ["9"]),
        ({"jql": 'project in ("EX", EX) order by created DESC', "fields": ["summary"]}, ["9"]),
        ({"jql": "project = NO"}, 400),
        ({"jql": "updated > -1d"}, None),
        ({"jql": "project = EX order by updated"}, None),
        ({"jql": "project = EX", "expand": "renderedFields"}, None),
        ({"jql": "project = EX", "fields": ["*all"]}, None),
    ],
)
def test_the_search_for_issues(asked: dict[str, Any], answer: list[str] | int | None) -> None:
    client = Client(jira_issue(("logged-in",)))
    if answer is None:
        with pytest.raises(UnknownCall):
            client.post(f"{BASE}/rest/api/3/search/jql", json=asked)
        return
    response = client.post(f"{BASE}/rest/api/3/search/jql", json=asked)
    if isinstance(answer, int):
        assert response.status_code == answer
    else:
        assert [issue["id"] for issue in response.json()["issues"]] == answer and response.json()["isLast"]


# ---- the library, held against the model --------------------------------------------------------------


def differences(seed: int, options: Options, **how: Any) -> list[tuple[str, int, int]]:
    """Each item that the library's connectors read otherwise than the model: what they give, and what is right."""
    site = FakeSite(seed, options)
    found: list[tuple[str, int, int]] = []
    confluence, jira = ConfluenceACL(Client(site), f"{BASE}/wiki", **how), JiraACL(Client(site), BASE)
    for _ in range(12):
        for _ in range(5):
            site.change()
        got: dict[str, Levels] = {}
        for kind in ("page", "blogpost"):
            ids = [item.id for item in site.content.values() if item.kind == kind]
            got |= {f"{kind}/{number}": levels for number, levels in confluence.access_many(ids, kind).items()}
        for number, levels in jira.access_many(list(site.issues)).items() if site.issues else ():
            got[f"issue/{number}"] = levels
            got |= {f"comment/{comment}": shown for comment, shown in jira.comments(number).items()}
        for key, levels in got.items():
            acl = AccessLevels(CONFLUENCE_LEVELS)
            right = site.rule(key)
            if not lets_in(right, INDEXER, site.groups[INDEXER]):
                right = NOBODY  # closed to the indexing account, so nobody may find it
            stored = stored_rule(acl.with_access({}, levels))
            if not acl.fits(levels) or stored != right:
                found.append((key, stored, right))
    return found


@pytest.mark.parametrize("seed", range(FIRST, FIRST + 2 * SEEDS))
def test_the_library_reads_the_same_permissions(seed: int) -> None:
    assert differences(seed, Options()) == []


def test_the_library_leaves_out_public_access_to_spaces_unless_it_is_told() -> None:
    """Atlassian's guide says that every signed-in user views a space that is open to anonymous users. The library
    gives them nothing by default, which its own guide says too. It keeps people out and lets nobody in."""
    options = replace(CONFLUENCE, anonymous=True)
    found = [difference for seed in range(8) for difference in differences(seed, options)]
    assert found and not any(stored & ~right for _, stored, right in found)
    assert not any(differences(seed, options, anonymous=True) for seed in range(8))


def test_the_model_reads_stored_permissions_as_the_library_does() -> None:
    site = FakeSite(1)
    for _ in range(40):
        rules = [
            Access(
                [p[5:] for p in site._principals(2) if p.startswith("user:")],
                [p.removeprefix("group:") for p in site._principals(3, LICENSED, LOGGED_IN) if p[:5] != "user:"],
                everyone=site.rng.random() < 0.1,
            )
            for _ in range(site.rng.randint(1, 4))
        ]
        metadata = AccessLevels(JIRA_LEVELS).with_access({"kind": "x"}, rules)
        store = FakeStore(site)
        store.chunks["a"] = Document("a", "t1q", metadata)
        for account, groups in everybody():
            may = lets_in(stored_rule(metadata), account, groups)
            for chosen in (documented_filter, library_filter):
                assert bool(store.search("t1q", 1, chosen(account, groups | {LOGGED_IN}))) == may


# ---- the store and the process --------------------------------------------------------------------------


def test_the_store_notices_a_pair_that_never_was() -> None:
    site = wiki()
    page = put(site, 1, blocks=(("p", "t2q"),), state=VIEW, entries=["group:g-hr"])
    acl, staff, hr = AccessLevels(6), Access([INDEXER], ["g-staff"]), Access([INDEXER], ["g-hr"])
    store = FakeStore(site)
    store.add([Document("a", "t1q t2q", acl.with_access({}, [staff, hr]))])
    assert store.violations == [] and store.found() == dict.fromkeys(["t1q", "t2q"], site.rule(page))
    store.add([Document("b", "t2q", acl.with_access({}, [staff]))])
    assert "LEAK" in store.violations.pop()
    store.set_metadata({"a": acl.with_access({}, [Access()]), "nowhere": {}})
    assert "fewer people" in store.violations.pop() and store.violations == []
    store.strict = False
    store.set_metadata({"a": acl.with_access({}, [Access()])})
    assert store.violations == []
    store.add([Document("c", "t2q", {}), Document("d", "something", acl.with_access({}, [staff]))])
    assert "without permission fields" in store.violations[0] and "no text" in store.violations[1]
    assert store.delete(["a", "nowhere"]) == {"a"} and len(store) == 3


def test_a_chunk_with_words_of_two_items_is_for_those_who_may_read_both() -> None:
    """A comment with the title of its issue: staff may read the issue, and only HR the comment."""
    site = jira_issue(("group:g-staff",), comments=(Comment("20", (("p", "t20q"),), "group:g-hr"),))
    acl, staff, hr = AccessLevels(JIRA_LEVELS), Access([INDEXER], ["g-staff"]), Access([], ["g-hr"])
    store = FakeStore(site)
    store.add([Document("a", "t9q t20q", acl.with_access({}, [staff, hr]))])
    assert store.violations == []
    store.add([Document("a", "t9q t20q", acl.with_access({}, [staff]))])
    (said,) = store.violations
    assert "LEAK" in said and "comment/20" in said
    store.violations.clear()
    store.add([Document("a", "t9q t20q", acl.with_access({}, [staff, hr, Access(["acc-bob"])]))])
    (said,) = store.violations
    assert "fewer people" in said and "comment/20 and issue/9" in said


@pytest.mark.parametrize(("outcome", "stored"), [("refused", 1), ("lost", 2), ("stop", 1), ("stop-after", 2)])
def test_a_call_to_the_store_can_end_in_its_middle(outcome: str, stored: int) -> None:
    site = wiki()
    put(site, 1)
    store = FakeStore(site)
    process = store.process = Process(lambda step: outcome if step.number == 1 else None)
    fields = AccessLevels(6).with_access({}, [Access([INDEXER], ["g-staff"])])
    with pytest.raises(Stopped if outcome.startswith("stop") else Exception):
        store.add([Document(name, "t1q", fields) for name in "abc"])
    assert len(store) == stored
    if process.stopped:
        with pytest.raises(Stopped):
            store.delete(["a"])
        with pytest.raises(Stopped):
            Client(site, process).get(f"{BASE}/wiki/api/v2/space-role-mode")


@pytest.mark.parametrize(
    ("outcome", "status"), [("429", 429), ("500", 500), ("404", 404), ("broken", 200), ("timeout", None)]
)
def test_a_request_can_fail(outcome: str, status: int | None) -> None:
    client = Client(wiki(), Process(lambda step: outcome))
    with pytest.raises((HTTPStatusError, ValueError, TimedOut)):
        response = client.get(f"{BASE}/wiki/api/v2/space-role-mode")
        assert response.status_code == status
        response.raise_for_status().json()


def test_a_pass_that_does_not_end_is_stopped() -> None:
    def waits(client: Client, store: FakeStore, folder: Path) -> int:
        while True:
            with contextlib.suppress(Exception):
                client.get(f"{BASE}/wiki/api/v2/space-role-mode")

    with pytest.raises(Violation, match="does not end"):
        run_scenario(waits, 0, options=CONFLUENCE)


# ---- the model finds what is wrong, and only that ---------------------------------------------------


def library_filter(account: str, groups: frozenset[str]) -> Any:
    """The filter that the library's own authorizers give for both products."""
    authorizer = AnyOf(AccessLevels(CONFLUENCE_LEVELS).authorizer(), AccessLevels(JIRA_LEVELS).authorizer())
    return authorizer.filter_for(Subject(account, groups))


@pytest.mark.parametrize("seed", range(FIRST, FIRST + SEEDS))
def test_a_right_sync_passes(seed: int) -> None:
    report = run_scenario(reference(), seed, filter_for=library_filter)
    assert report.passes >= 10 and report.quiet >= 2 and report.decisions > 50


def first_seed(fault: str, options: Options, most: int) -> int | None:
    """How many seeds it takes until the model notices, or None. The right sync has to pass where the fault fails."""
    for seed in range(FIRST, FIRST + most):
        try:
            run_scenario(reference(fault, options), seed, options=options)
        except Violation:
            run_scenario(reference("", options), seed, options=options)
            return seed - FIRST + 1
    return None


@pytest.mark.parametrize(("fault", "options"), FAULTS, ids=[f"{fault}, {o.products[0]}" for fault, o in FAULTS])
def test_a_planted_fault_is_caught(fault: str, options: Options) -> None:
    assert first_seed(fault, options, 60) is not None


@pytest.mark.parametrize("options", [CONFLUENCE, JIRA], ids=["confluence", "jira"])
def test_a_right_sync_can_end_at_any_step(options: Options) -> None:
    found = [at_every_step(reference("", options), FIRST + i, "stop", every=EVERY, options=options) for i in range(4)]
    stops = sum(report.stops for report in found)
    assert stops >= 5 and sum(report.quiet for report in found) > stops


@pytest.mark.parametrize("outcome", ["429", "500", "404", "broken", "timeout"])
def test_any_step_of_a_right_sync_can_fail(outcome: str) -> None:
    report = at_every_step(reference(), FIRST, outcome, every=4 * EVERY)
    assert report.failures >= 3


@pytest.mark.parametrize(
    "options",
    [
        Options(products=("jira",), comments=False),
        Options(products=("confluence",), anonymous=True),
        Options(sources_can_close=True),
        Options(lists_lag=False, live_version_moves=True, updated_moves=True, trash_is_shown=False),
    ],
    ids=["without comments", "public spaces", "sources that close", "a site that answers every question well"],
)
def test_a_right_sync_passes_on_other_sites(options: Options) -> None:
    for seed in range(FIRST, FIRST + max(SEEDS // 8, 2)):
        run_scenario(reference("", options), seed, options=options)
