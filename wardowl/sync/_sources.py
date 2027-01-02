"""The items that a sync copies from Confluence Cloud and Jira Cloud: which there are, their versions and own text.

Texts are asked for in the document format only. The rendered formats also hold what a macro fetched from
other pages, with the rights of the account that asks.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from wardowl.sync import AccessLevels
from wardowl.sync._pass import Content, Levels
from wardowl.sync._text import Block, read_document
from wardowl.sync.confluence import ConfluenceACL
from wardowl.sync.jira import JiraACL, _Gone, _Reading

__all__ = ["ConfluenceSource", "JiraSource"]

_KINDS = {"page": "/pages", "blogpost": "/blogposts"}


def _field(entry: Any, *names: str) -> str:
    """The text or number at this place of an answer, as text. Without it the answer is of no use."""
    value = entry
    for name in names:
        value = value.get(name) if isinstance(value, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, (str, int)) or value == "":
        raise ValueError(f"an answer came without {'.'.join(names)}")
    return str(value)


def _named(what: str, keys: Iterable[str]) -> list[str]:
    """The keys of spaces or projects, each once. They become part of a query."""
    if isinstance(keys, str):
        raise TypeError(f"{what} must be a collection of keys, not a single string")
    found = list(dict.fromkeys(keys))
    if not found:
        raise ValueError(f"{what} names nothing to read")
    for key in found:
        if not isinstance(key, str) or not key.isascii() or not key.replace("~", "").replace("_", "").isalnum():
            raise ValueError(f"{what} holds {key!r}, which is not a key")
    return found


class ConfluenceSource:
    """The pages and blog posts of these spaces. Attachments, whiteboards and databases are left out."""

    def __init__(self, reader: ConfluenceACL, acl: AccessLevels, spaces: Iterable[str], name: str, shown: str) -> None:
        self.reader = reader
        self.acl = acl
        self.keys = _named("spaces", spaces)
        self.name = name
        self.shown = shown  # where people open it: credentials of an app read from another address
        self.absent: list[str] = []
        self.ids: dict[str, str] = {}

    def listed(self) -> dict[str, str]:
        spaces = self.reader._results("/spaces", keys=",".join(self.keys))
        self.ids = {_field(space, "id"): _field(space, "key") for space in spaces}
        self.absent = [key for key in self.keys if key not in self.ids.values()]
        return {
            f"{kind}/{_field(entry, 'id')}": _field(entry, "version", "number")
            for space in self.ids
            for kind, path in _KINDS.items()
            for entry in self.reader._results(f"/spaces/{space}{path}")
        }

    def levels(self, items: Sequence[str]) -> dict[str, Levels]:
        found: dict[str, Levels] = {}
        for kind, ids in _by_kind(items).items():
            for content_id, levels in self.reader.access_many(ids, kind).items():
                found[f"{kind}/{content_id}"] = {"": levels}
        return found

    def read(self, items: Sequence[str]) -> dict[str, Content]:
        found: dict[str, Content] = {}
        for kind, ids in _by_kind(items).items():
            asked = {"id": ",".join(ids), "body-format": "atlas_doc_format"}
            for entry in self.reader._results(_KINDS[kind], **asked):
                content_id, place = _field(entry, "id"), _field(entry, "spaceId")
                if content_id not in ids or place not in self.ids:
                    continue
                blocks, left_out = read_document(json.loads(_field(entry, "body", "atlas_doc_format", "value")))
                found[f"{kind}/{content_id}"] = Content(
                    _field(entry, "version", "number"),
                    place,
                    str(entry.get("title") or ""),
                    f"{self.shown}/pages/viewpage.action?pageId={content_id}",
                    {"": blocks},
                    left_out,
                )
        return found

    def versions(self, items: Sequence[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        for item in items:
            kind, content_id = item.split("/")
            entry = self.reader._find(f"{_KINDS[kind]}/{content_id}")
            if entry is not None and entry.get("status") in ("current", "archived"):
                found[item] = _field(entry, "version", "number")
        return found


class JiraSource:
    """The issues of these projects: summary and description, and with `comments` each comment in chunks of its own."""

    def __init__(
        self,
        reader: JiraACL,
        acl: AccessLevels,
        projects: Iterable[str],
        name: str,
        shown: str,
        *,
        comments: bool = False,
    ) -> None:
        self.reader = reader
        self.acl = acl
        self.keys = _named("projects", projects)
        self.name = name
        self.shown = shown
        self.comments = comments
        self.absent: list[str] = []

    def listed(self) -> dict[str, str]:
        self.absent = []
        found: dict[str, str] = {}
        for key in self.keys:
            issues = self._search(f'project = "{key}" ORDER BY created ASC')
            if issues is None:
                self.absent.append(key)
            else:
                found |= {_field(issue, "id"): _field(issue, "fields", "updated") for issue in issues}
        return found

    def _search(self, query: str) -> list[Mapping[str, Any]] | None:
        """Every issue the query finds, or None when Jira knows no such project, or does not show it."""
        found: list[Mapping[str, Any]] = []
        asked: dict[str, Any] = {"jql": query, "fields": ["updated"], "maxResults": 100}
        seen: set[str] = set()
        while True:
            try:
                body = self.reader._ask("post", "/search/jql", json=asked)
            except Exception as exc:  # the client's own kind of error: only its status says more
                if getattr(getattr(exc, "response", None), "status_code", None) != 400 or found:
                    raise
                return None
            issues, following = body.get("issues"), body.get("nextPageToken")
            if not isinstance(issues, list):
                raise ValueError("Jira answered /search/jql without a list of issues")
            found += issues
            if following is None:
                return found
            if not isinstance(following, str) or following in seen:
                raise ValueError("Jira answered /search/jql with a page that leads nowhere new")
            seen.add(following)
            asked["nextPageToken"] = following

    def levels(self, items: Sequence[str]) -> dict[str, Levels]:
        reading = _Reading(self.reader)
        own = reading.issues(list(items))
        return {i: {"": own[i], **(reading.comments(i) if self.comments else {})} for i in items if i in own}

    def _fetch(self, items: Sequence[str], fields: list[str]) -> dict[str, Mapping[str, Any]]:
        reading = _Reading.__new__(_Reading)  # only its request, which needs no permissions of its own
        reading.acl, reading.fields = self.reader, fields
        return reading.fetch(list(items))

    def read(self, items: Sequence[str]) -> dict[str, Content]:
        found: dict[str, Content] = {}
        for item, issue in self._fetch(items, ["summary", "description", "updated", "project"]).items():
            fields, place = issue.get("fields"), _field(issue, "fields", "project", "key")
            if place not in self.keys or not isinstance(fields, Mapping):
                continue
            description = fields.get("description")
            blocks, left_out = ([], 0) if description is None else read_document(description)
            parts: dict[str, Sequence[Block]] = {"": blocks}
            if self.comments:
                for comment in self._comments(item):
                    parts[_field(comment, "id")], more = read_document(comment.get("body"))
                    left_out += more
            key = _field(issue, "key")
            title = f"{key}: {fields.get('summary') or ''}"
            url = f"{self.shown}/browse/{key}"
            found[item] = Content(_field(issue, "fields", "updated"), place, title, url, parts, left_out)
        return found

    def _comments(self, item: str) -> list[Mapping[str, Any]]:
        try:
            return self.reader._listed(f"/issue/{item}/comment", "comments")
        except _Gone:
            return []

    def versions(self, items: Sequence[str]) -> dict[str, str]:
        return {i: _field(issue, "fields", "updated") for i, issue in self._fetch(items, ["updated"]).items()}


def _by_kind(items: Sequence[str]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for item in items:
        kind, content_id = item.split("/")
        found.setdefault(kind, []).append(content_id)
    return found
