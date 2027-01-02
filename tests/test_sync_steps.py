"""Single steps of `wardowl sync`, where a random site would meet the moment that matters only now and then."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from wardowl import cli
from wardowl.authz import AuthorizationError
from wardowl.sync import Access, AccessLevels, _command
from wardowl.sync._pass import Content, run
from wardowl.sync._sources import ConfluenceSource, JiraSource
from wardowl.sync._state import SyncState
from wardowl.sync._text import Block

ANN, BOB, NOBODY = Access(["ann"]), Access(["ann", "bob"]), Access()


class Site:
    """One item. Each reading of its text or its permissions takes the next of the answers that are given."""

    name = "site"
    acl = AccessLevels(1)

    def __init__(self, texts, readers):
        self.texts, self.readers, self.absent = list(texts), list(readers), []

    def _next(self, answers):
        return answers.pop(0) if len(answers) > 1 else answers[0]

    def listed(self):
        return {"1": ""}

    def levels(self, items):
        return {item: {"": (self._next(self.readers),)} for item in items}

    def read(self, items):
        return {item: Content("1", "", "", {"": [Block(self._next(self.texts))]}) for item in items}


class Kept:
    """A store that remembers each text with the readers it was ever stored with."""

    def __init__(self):
        self.now, self.ever = {}, set()

    def add(self, documents):
        for d in documents:
            self.now[d.id] = d
            (readers,) = [value for key, value in d.metadata.items() if key.startswith("allowed_users_")]
            self.ever.add((d.text, tuple(sorted(readers))))

    def set_metadata(self, metadata):
        return [name for name in metadata if name in self.now]

    def delete(self, ids):
        for name in ids:
            self.now.pop(name, None)


def one_pass(site, store, folder):
    with SyncState(folder / "state", "a store") as state:
        return run(site, store, state)


def test_a_text_is_not_stored_with_permissions_that_came_after_it(tmp_path):
    """The secret is taken out of the page, and then the page is opened, while the pass reads it."""
    store = Kept()
    report = one_pass(Site(["secret", "clean"], [ANN, ANN, BOB]), store, tmp_path)
    assert store.ever == {("clean", ("ann", "bob"))}
    assert report.complete


def test_an_item_whose_permissions_change_at_every_reading_is_left_for_later_and_named(tmp_path):
    store = Kept()
    report = one_pass(Site(["text"], [ANN, BOB] * 9), store, tmp_path)
    assert not store.ever
    assert report.later == ["1"]
    assert not report.complete


@pytest.mark.parametrize("missing", ["text", "permissions"])
def test_a_comment_that_one_answer_lacks_is_asked_for_again(tmp_path, missing):
    """Otherwise it would stay out of the store until the item changes again, as its version is stored."""
    site, store = Site(["text"], [ANN]), Kept()
    whole = {"": [Block("text")], "9": [Block("comment")]}
    told = [{"": whole[""]}, whole] if missing == "text" else [whole]
    levels = (
        [{"": (ANN,)}] * 3 + [{"": (ANN,), "9": (BOB,)}] if missing == "permissions" else [{"": (ANN,), "9": (BOB,)}]
    )
    site.read = lambda items: {item: Content("1", "", "", site._next(told)) for item in items}
    site.levels = lambda items: {item: site._next(levels) for item in items}
    assert one_pass(site, store, tmp_path).complete
    assert {d.text: d.metadata["allowed_users_1of1"] for d in store.now.values()} == {
        "text": ["ann"],
        "comment": ["ann", "bob"],
    }


@pytest.mark.parametrize("version", ["", "1"])
def test_an_item_under_more_rules_than_fit_is_named_in_every_pass(tmp_path, version):
    rules = tuple(Access(groups=[name, "all"]) for name in ("a", "b", "c"))
    site, store = Site(["text"], [ANN]), Kept()
    site.listed = lambda: {"1": version}
    site.levels = lambda items: {item: {"": rules} for item in items}
    first, second = one_pass(site, store, tmp_path), one_pass(site, store, tmp_path)
    assert (first.written, second.unchanged) == (1, 1)
    assert first.narrowed == second.narrowed == {"1": 3}
    assert first.complete
    site.levels = lambda items: {item: {"": rules[:1] * 3} for item in items}
    assert one_pass(site, store, tmp_path).narrowed == {}


def test_an_item_that_nobody_may_read_any_more_is_removed(tmp_path):
    store = Kept()
    one_pass(Site(["text"], [ANN]), store, tmp_path)
    assert len(store.now) == 1
    report = one_pass(Site(["text"], [NOBODY]), store, tmp_path)
    assert not store.now
    assert report.unreadable == 1


def page(**changes):
    body = {"atlas_doc_format": {"value": '{"type": "doc", "version": 1, "content": []}'}}
    return {
        "id": "7",
        "status": "current",
        "spaceId": "1",
        "title": "t",
        "version": {"number": 2},
        "body": body,
    } | changes


@pytest.mark.parametrize(
    ("answer", "there"),
    [
        (page(), True),
        (page(status="archived"), True),
        (page(status="trashed"), False),
        (page(status="draft"), False),
        (page(spaceId="2"), False),  # moved to a space that is not copied
        (None, False),
    ],
)
def test_a_page_counts_only_while_it_is_in_a_space_that_is_copied(answer, there):
    asked = []
    reader = SimpleNamespace(
        _results=lambda path, **more: [{"id": "1", "key": "DOC"}] if path == "/spaces" else [],
        _find=lambda path, params: asked.append((path, params)) or answer,
    )
    source = ConfluenceSource(reader, AccessLevels(1), ["DOC"], "confluence", "https://example.com/wiki")
    source.listed()
    assert list(source.read(["page/7"])) == (["page/7"] if there else [])
    assert asked == [("/pages/7", {"body-format": "atlas_doc_format"})]  # the page itself, and no list


class Refused(Exception):
    def __init__(self, status):
        self.response = SimpleNamespace(status_code=status)


def jira(*answers):
    def ask(method, path, json):
        answer = answers[1 if "nextPageToken" in json else 0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return JiraSource(SimpleNamespace(_ask=ask), AccessLevels(2), ["OPS"], "jira", "https://example.com")


FIRST = {"issues": [{"id": "1", "fields": {"updated": "today"}}], "nextPageToken": "more"}


def test_a_list_of_issues_that_ends_in_an_error_is_no_list():
    for status in (400, 500):
        with pytest.raises(Refused):
            jira(FIRST, Refused(status)).listed()
    assert jira(FIRST, {"issues": []}).listed() == {"1": "today"}
    nowhere = jira(Refused(400))
    assert nowhere.listed() == {}
    assert nowhere.absent == ["OPS"]


def test_a_request_without_an_answer_is_sent_again(monkeypatch):
    pauses = []
    monkeypatch.setattr(_command.time, "sleep", pauses.append)
    answers = [AuthorizationError("no answer"), (429, None), (200, "here")]

    def ask():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert _command.patiently(ask) == (200, "here")
    assert len(pauses) == 2


@pytest.mark.parametrize("numbers", [[0, 0], [0, 2], [1, 2], [0], [0, 1, 2]])
def test_every_text_needs_the_embedding_that_names_it(numbers):
    """With one left out, the texts after it would be stored with the embeddings of others."""
    data = [{"index": n, "embedding": [float(n + 1)]} for n in numbers]
    client = SimpleNamespace(read_json=lambda *args: (200, {"data": data}))
    with pytest.raises(RuntimeError, match="left out some of the texts"):
        cli._Embedding(client, {}, None).many(["a", "b"])
