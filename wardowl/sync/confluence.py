"""Confluence Cloud: who may read a page, from its space and every restriction above it.

Confluence asks several questions of a reader, and all of them must say yes: may they view the
space, and does each restricted page, folder, whiteboard or database, from the content itself up
to the top of its tree, let them in? `ConfluenceACL` reads the answers with your HTTP client, one
`Access` for the space and one for each item whose viewing is restricted. `AccessLevels` stores
them on the chunks and gives the authorizer that requires every one::

    acl = AccessLevels(3)
    levels = confluence.access(page_id)
    backend.set_metadata({cid: acl.with_access(metadata, levels) for cid, metadata in chunks.items()})

It uses the REST API v2 and never imports a client: bring an `httpx.Client` or a
`requests.Session`. Confluence Data Center has another API, which this module does not read.

Confluence's grants map onto subjects like this:

* a user is an Atlassian account id, in `users`;
* a group is its group id, not its name, in `groups`. A subject's `groups` must list the id of
  every group the user belongs to;
* a class of users, such as "All Confluence users", is the group `"class:<id>"`, for example
  `"class:all-licensed-users"`, which your application gives to the subjects that are in it.

What counts, and what does not:

* a page's own permissions count only when its viewing is restricted. On an open page, or one
  where only editing is restricted, they change nothing about who may read it;
* an entry that lets its holder edit a restricted page lets it view the page too;
* access to a page without access to its space is not enough, as in Confluence;
* anonymous access to a space gives nothing unless you pass `anonymous=True`. It would let every
  subject read the space, and a site can switch anonymous access off without the space saying so;
* a principal, role, state or kind of parent this module does not know grants nothing.

Content that is gone, that the credentials cannot see, or that is a draft or in the trash is
readable by nobody, and so is content below an item the credentials cannot see. Whether a user may
use Confluence at all is not in these answers: give a user's account id and groups to a subject only
while that user has access to the site.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from wardowl.sync import Access

__all__ = ["USER_CLASSES", "ConfluenceACL", "restriction_access", "space_access"]

USER_CLASSES = frozenset({"all-licensed-users", "all-product-admins", "authenticated-users", "jsm-project-admins"})
"""The classes of users a space can grant a role to, apart from `anonymous-users`."""

_PATHS = {
    "page": "pages",
    "blogpost": "blogposts",
    "whiteboard": "whiteboards",
    "database": "databases",
    "folder": "folders",
    "embed": "embeds",
}
_MODES = frozenset({"PRE_ROLES", "ROLES_TRANSITION", "ROLES"})
_READABLE = frozenset({"current", "archived"})  # not a draft, not in the trash
_VIEW_SPACE = "read/space"  # the id of the permission to view a space, in a role's permissions
_EVERYONE = Access(everyone=True)
_NOBODY = Access()


class _Gone(Exception):
    """Confluence says these credentials can see nothing there: deleted, or hidden from them."""


@dataclass(frozen=True)
class _Item:
    space_id: str
    parent: tuple[str, str] | None  # its kind and id
    viewers: Access  # everyone, unless viewing this item is restricted


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def restriction_access(state: Any, permissions: Iterable[Mapping[str, Any]] = ()) -> Access:
    """Who an item's own restriction lets view it, from its restriction state and permissions.

    `state` is what `GET /{type}/{id}/restriction-state` returns under `state`, and `permissions`
    the entries of `GET /{type}/{id}/permissions`, which count only when viewing is restricted.
    `OPEN` and `EDIT_RESTRICTED` let everyone view who passes the other levels. A state this module
    does not know lets in nobody.
    """
    if state in ("OPEN", "EDIT_RESTRICTED"):
        return _EVERYONE
    if state != "VIEW_RESTRICTED":
        return _NOBODY
    found: dict[str, set[str]] = {"user": set(), "group": set()}
    for permission in permissions:
        entry = _mapping(permission)
        principal = _mapping(entry.get("principal"))
        name = _text(principal.get("principalId"))
        kind = principal.get("principalType")
        # Each principal has one entry, and "update" allows viewing as well as editing.
        if entry.get("operation") in ("read", "update") and kind in ("user", "group") and name is not None:
            found[kind].add(name)
    return Access(found["user"], found["group"])


def space_access(
    permissions: Iterable[Mapping[str, Any]] = (),
    assignments: Iterable[Mapping[str, Any]] = (),
    roles: Iterable[Mapping[str, Any]] = (),
    *,
    class_prefix: str = "class:",
    anonymous: bool = False,
) -> Access:
    """Who may view a space, from its permissions, its role assignments and the site's roles.

    `permissions` are the entries of `GET /spaces/{id}/permissions`, for a site or a user that has
    no roles yet; `assignments` those of `GET /spaces/{id}/role-assignments`; and `roles` those of
    `GET /space-roles`. A role counts when its permissions include viewing the space. With
    `anonymous=True`, a role for anonymous users lets everyone in.
    """
    users: set[str] = set()
    groups: set[str] = set()
    everyone = False
    for permission in permissions:
        entry = _mapping(permission)
        operation, principal = _mapping(entry.get("operation")), _mapping(entry.get("principal"))
        name, kind = _text(principal.get("id")), principal.get("type")
        if operation.get("key") != "read" or operation.get("targetType") != "space" or name is None:
            continue
        if kind == "user":
            users.add(name)
        elif kind == "group":
            groups.add(name)
    viewing = set()
    for role in map(_mapping, roles):
        allowed = role.get("spacePermissions")
        if isinstance(allowed, list) and _VIEW_SPACE in allowed and _text(role.get("id")) is not None:
            viewing.add(role["id"])
    for assignment in map(_mapping, assignments):
        principal = _mapping(assignment.get("principal"))
        name, kind = _text(principal.get("principalId")), principal.get("principalType")
        role_id = _text(assignment.get("roleId"))
        if role_id not in viewing or name is None:
            continue
        if kind == "USER":
            users.add(name)
        elif kind == "GROUP":
            groups.add(name)
        elif kind == "ACCESS_CLASS" and name in USER_CLASSES:
            groups.add(class_prefix + name)
        elif kind == "ACCESS_CLASS" and name == "anonymous-users" and anonymous:
            everyone = True
    return Access(users, groups, everyone)


class ConfluenceACL:
    """Reads who may read content in Confluence Cloud, through its REST API v2.

    `client` is an `httpx.Client` or a `requests.Session` that carries the credentials, and
    `base_url` is the site's address up to `/wiki`: `"https://example.atlassian.net/wiki"`, or with
    OAuth `"https://api.atlassian.com/ex/confluence/<cloud id>/wiki"`.

    The credentials must see every page you index and everything above it. Content they cannot see
    (HTTP 404) is readable by nobody, so deleting a page, or hiding it from the indexer, revokes
    access. Every other error is raised: a page whose permissions could not be read should keep the
    ones it has. So is a 404 for the site's own settings, since a wrong address or lost credentials
    would otherwise hide every page.

    A subject in the class `<id>` has the group `class_prefix + <id>`, for the ids in
    `USER_CLASSES`. `anonymous=True` lets everyone view the spaces that anonymous users may view.
    """

    def __init__(self, client: Any, base_url: str, *, class_prefix: str = "class:", anonymous: bool = False) -> None:
        if urlsplit(base_url).scheme not in ("http", "https"):
            raise ValueError("base_url must be the site's address, such as https://example.atlassian.net/wiki")
        if not class_prefix:
            raise ValueError("class_prefix must be non-empty, to keep classes of users apart from groups")
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.class_prefix = class_prefix
        self.anonymous = anonymous

    def access(self, content_id: str | int, kind: str = "page") -> tuple[Access, ...]:
        """The levels a reader must pass to read the content: its space, then each restriction from it up.

        `kind` is `"page"`, `"blogpost"`, `"whiteboard"`, `"database"`, `"folder"` or `"embed"`. An
        attachment or a comment is read by whoever reads the content it is on: pass that content's id.
        """
        return self.access_many([content_id], kind)[str(content_id)]

    def access_many(self, content_ids: Iterable[str | int], kind: str = "page") -> dict[str, tuple[Access, ...]]:
        """`access` for several items, by id. Spaces and items above more than one of them are read once.

        Everything is read after the call starts, so a change made before it is always seen. An
        error is raised for the whole call, with a note naming the content it was reading.
        """
        if kind not in _PATHS:
            raise ValueError(f"kind must be one of {', '.join(sorted(_PATHS))}, not {kind!r}")
        if isinstance(content_ids, str):
            raise TypeError("content_ids must be a collection of ids, not a single string")
        ids = list(dict.fromkeys(str(i) for i in content_ids))
        for content_id in ids:
            if not (content_id.isascii() and content_id.isdigit()):
                raise ValueError(f"a content id is a number, not {content_id!r}")
        if not ids:
            return {}
        reading = _Reading(self)
        found: dict[str, tuple[Access, ...]] = {}
        for content_id in ids:
            try:
                found[content_id] = reading.levels((kind, content_id))
            except Exception as exc:
                exc.add_note(f"while reading who may read {kind} {content_id} in Confluence")
                raise
        return found

    def _get(self, path: str, params: Mapping[str, str | int] | None = None) -> Mapping[str, Any]:
        """The JSON object at `path` of the API v2. HTTP 404 raises `_Gone`."""
        response = self.client.get(
            f"{self.base_url}/api/v2{path}", params=dict(params or {}), headers={"Accept": "application/json"}
        )
        if response.status_code == 404:
            raise _Gone(path)
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError(f"Confluence answered {path} with HTTP {response.status_code}, not 200")
        body = response.json()
        if not isinstance(body, Mapping):
            raise ValueError(f"Confluence answered {path} with {type(body).__name__}, not a JSON object")
        return body

    def _find(self, path: str, params: Mapping[str, str | int] | None = None) -> Mapping[str, Any] | None:
        """The JSON object at `path`, or None when these credentials can see nothing there."""
        try:
            return self._get(path, params)
        except _Gone:
            return None

    def _results(self, path: str, **asked: str) -> list[Mapping[str, Any]]:
        """Every entry of the list at `path`, across all pages."""
        found: list[Mapping[str, Any]] = []
        params: dict[str, str | int] = {"limit": 250, **asked}
        seen: set[str] = set()
        while True:
            body = self._get(path, params)
            entries = body.get("results")
            if not isinstance(entries, list):
                raise ValueError(f"Confluence answered {path} without a list of results")
            found += entries
            following = _mapping(body.get("_links")).get("next")
            if not following:
                return found
            # Only the cursor is taken from the link: the credentials go to base_url and nowhere else.
            query = urlsplit(str(following)).query.split("&")
            cursor = next((unquote(part[7:]) for part in query if part.startswith("cursor=")), "")
            if not cursor or cursor in seen:
                raise ValueError(f"Confluence answered {path} with a link to more results that leads nowhere new")
            seen.add(cursor)
            params["cursor"] = cursor


class _Reading:
    """One call's answers: each space and item is read at most once, and never kept for the next call."""

    def __init__(self, acl: ConfluenceACL) -> None:
        self.acl = acl
        self.items: dict[tuple[str, str], _Item | None] = {}
        self.spaces: dict[str, Access] = {}
        try:
            self.mode = acl._get("/space-role-mode").get("mode")
            self.roles = [] if self.mode == "PRE_ROLES" else acl._results("/space-roles")
        except _Gone as exc:
            raise ValueError(
                "Confluence does not show these credentials how the site gives access to spaces (HTTP 404 for "
                f"{exc}): check that base_url ends in /wiki and that the credentials are still valid"
            ) from None
        if self.mode not in _MODES:
            raise ValueError(f"Confluence gives access to spaces in a way this version does not know: {self.mode!r}")

    def levels(self, key: tuple[str, str]) -> tuple[Access, ...]:
        found: list[Access] = []
        space_id: str | None = None
        above: tuple[str, str] | None = key
        seen: set[tuple[str, str]] = set()
        while above is not None:
            if above in seen:
                raise ValueError(f"Confluence lists {above[0]} {above[1]} above itself")
            seen.add(above)
            item = self.item(above)
            if item is None or (space_id is not None and item.space_id != space_id):
                return (_NOBODY,)
            space_id = item.space_id
            if not item.viewers.everyone:
                found.append(item.viewers)
            above = item.parent
        assert space_id is not None
        return (self.space(space_id), *found)

    def item(self, key: tuple[str, str]) -> _Item | None:
        if key not in self.items:
            try:
                self.items[key] = self.read_item(*key)
            except _Gone:
                self.items[key] = None
        return self.items[key]

    def read_item(self, kind: str, content_id: str) -> _Item | None:
        segment = _PATHS.get(kind)
        if segment is None or not (content_id.isascii() and content_id.isdigit()):
            return None  # a kind of parent this module does not know may carry restrictions of its own
        path = f"/{segment}/{content_id}"
        body = self.acl._get(path)
        space_id = _text(body.get("spaceId"))
        if space_id is None or not (space_id.isascii() and space_id.isdigit()):
            raise ValueError(f"Confluence answered {path} without the space it is in")
        if body.get("status") not in _READABLE:
            return None
        parent = None
        if kind != "blogpost":  # a blog post is in no tree
            if "parentId" not in body:
                raise ValueError(f"Confluence answered {path} without saying what is above it")
            if body["parentId"] is not None:
                parent = (str(body.get("parentType")), str(body["parentId"]))
        if kind == "embed":  # Smart Links in the content tree have no restrictions of their own
            return _Item(space_id, parent, _EVERYONE)
        state = self.acl._get(f"{path}/restriction-state").get("state")
        entries = self.acl._results(f"{path}/permissions") if state == "VIEW_RESTRICTED" else []
        return _Item(space_id, parent, restriction_access(state, entries))

    def space(self, space_id: str) -> Access:
        if space_id not in self.spaces:
            path = f"/spaces/{space_id}"
            try:
                # A site moving to roles has both, and they add up. A site on roles alone no longer
                # reads the permissions given one by one, so what is left of them must not count.
                permissions = [] if self.mode == "ROLES" else self.acl._results(f"{path}/permissions")
                assignments = [] if self.mode == "PRE_ROLES" else self.acl._results(f"{path}/role-assignments")
            except _Gone:
                self.spaces[space_id] = _NOBODY
            else:
                self.spaces[space_id] = space_access(
                    permissions,
                    assignments,
                    self.roles,
                    class_prefix=self.acl.class_prefix,
                    anonymous=self.acl.anonymous,
                )
        return self.spaces[space_id]
