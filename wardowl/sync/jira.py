"""Jira Cloud: who may read an issue, from its project's permissions and its security level.

Jira asks a reader up to two questions about an issue, and both must say yes: may they browse the
project, and, when the issue has a security level, are they a member of that level? A comment can ask
a third, since its author may show it to one group or project role only. `JiraACL` reads the answers
with your HTTP client, one `Access` for each question. `AccessLevels` stores them on the chunks and
gives the authorizer that requires every one::

    acl = AccessLevels(2)
    found = jira.access_many(issue_ids)
    backend.set_metadata({cid: acl.with_access(metadata, found[issue_id]) for cid, issue_id, metadata in chunks})

It uses the REST API v3 and never imports a client: bring an `httpx.Client` or a
`requests.Session`. Jira Data Center has another API, which this module does not read.

Jira's grants map onto subjects like this:

* a user is an Atlassian account id, in `users`. The assignee, the reporter, the project lead and
  the people in a user picker field are users too, read from the issue or the project;
* a group is its group id, not its name, in `groups`. A subject's `groups` must list the id of
  every group the user belongs to. The groups in a group picker field count as well;
* a project role is the users and groups that hold it in the issue's project;
* access to an application, such as Jira Software, is the groups that give it;
* "any logged in user" is the group `"class:logged-in"`, which your application gives to every
  subject that is signed in to the site.

What grants nothing:

* public access ("anyone on the web") gives signed-in users access, and everyone else only when you
  pass `anonymous=True`, since a site can switch public access off without the scheme saying so;
* customers who may use the portal only, as they cannot open the issue in Jira;
* team-managed projects, which keep their permissions elsewhere, and archived projects;
* a kind of holder this module does not know.

An issue that is gone, or that the credentials cannot see, is readable by nobody. Whether a user may
use Jira at all is not in these answers: give a user's account id and groups to a subject only while
that user has access to the site.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

from wardowl.sync import Access

__all__ = ["JiraACL", "holder_access"]

_BROWSE = "BROWSE_PROJECTS"
_LOGGED_IN = "logged-in"
_FIELDS = ("project", "security", "assignee", "reporter")
_BATCH = 100  # issues in one request, whatever the fields
_NOBODY = Access()


class _Gone(Exception):
    """Jira says these credentials can see nothing there: deleted, or hidden from them."""


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _id(value: Any) -> str | None:
    """An id, which Jira writes as a number in some answers and as text in others."""
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else _text(value)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _ids(value: Any, key: str) -> set[str]:
    """The ids under `key` in a field that holds one user or group, or a list of them."""
    entries = value if isinstance(value, list) else [value]
    return {name for entry in entries if (name := _text(_mapping(entry).get(key))) is not None}


def holder_access(
    holders: Iterable[Mapping[str, Any]],
    fields: Mapping[str, Any] | None = None,
    *,
    lead: str | None = None,
    roles: Mapping[str, Access] | None = None,
    applications: Mapping[str, Access] | None = None,
    class_prefix: str = "class:",
    anonymous: bool = False,
) -> Access:
    """Who the holders of a permission, or the members of a security level, are for one issue.

    `holders` are Jira's holder objects and `fields` the issue's fields. `lead` is the account id of
    the project's lead, `roles` maps the id of each project role to who has it in the project, and
    `applications` the key of each application to who may use it. A holder that is not known, or that
    names something missing from these, grants nothing.
    """
    values = fields or {}
    users: set[str] = set()
    groups: set[str] = set()
    everyone = False
    for holder in map(_mapping, holders):
        kind, name = holder.get("type"), _id(holder.get("value"))
        if name is None and kind in ("user", "group"):  # some answers describe the holder instead of naming it
            name = _text(_mapping(holder.get(kind)).get("accountId" if kind == "user" else "groupId"))
        also: Access | None = None
        if kind == "user" and name is not None:
            users.add(name)
        elif kind == "group" and name is not None:
            groups.add(name)
        elif kind in ("assignee", "reporter"):
            users |= _ids(values.get(kind), "accountId")
        elif kind == "projectLead" and lead is not None:
            users.add(lead)
        elif kind == "projectRole" and name is not None:
            also = (roles or {}).get(name)
        elif kind == "userCustomField" and name is not None:
            users |= _ids(values.get(name), "accountId")
        elif kind == "groupCustomField" and name is not None:
            groups |= _ids(values.get(name), "groupId")
        elif kind == "applicationRole":
            # Without a name it is "any logged in user". A name in either place is an application.
            application = name or _id(holder.get("parameter"))
            if application is None:
                groups.add(class_prefix + _LOGGED_IN)
            else:
                also = (applications or {}).get(application)
        elif kind == "anyone":
            groups.add(class_prefix + _LOGGED_IN)
            everyone = everyone or anonymous
        if also is not None:
            users |= also.users
            groups |= also.groups
    return Access(users, groups, everyone)


@dataclass(frozen=True)
class _Project:
    holders: tuple[Mapping[str, Any], ...]  # of the permission to browse it
    lead: str | None
    has_levels: bool  # its issues can have a security level


class JiraACL:
    """Reads who may read issues and comments in Jira Cloud, through its REST API v3.

    `client` is an `httpx.Client` or a `requests.Session` that carries the credentials, and
    `base_url` is the site's address: `"https://example.atlassian.net"`, or with OAuth
    `"https://api.atlassian.com/ex/jira/<cloud id>"`.

    The credentials need the global permission *Administer Jira*, without which Jira does not show
    who is in a security level, and must see every issue you index. An issue they cannot see is
    readable by nobody, so deleting an issue, or hiding it from the indexer, revokes access. Every
    other error is raised: an issue whose permissions could not be read should keep the ones it has.

    A subject that is signed in to the site has the group `class_prefix + "logged-in"`.
    `anonymous=True` lets everyone read the projects that are open to the public.
    """

    def __init__(self, client: Any, base_url: str, *, class_prefix: str = "class:", anonymous: bool = False) -> None:
        if urlsplit(base_url).scheme not in ("http", "https"):
            raise ValueError("base_url must be the site's address, such as https://example.atlassian.net")
        if not class_prefix:
            raise ValueError("class_prefix must be non-empty, to keep classes of users apart from groups")
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.class_prefix = class_prefix
        self.anonymous = anonymous

    def access(self, issue: str | int) -> tuple[Access, ...]:
        """The levels a reader must pass to read the issue: its project, then its security level if it has one.

        `issue` is an id or a key, such as `"EX-1"`. Attachments and the issue's fields are read by
        whoever reads the issue. Comments and work logs can be restricted further: see `comments`.
        """
        return self.access_many([issue])[str(issue)]

    def access_many(self, issues: Iterable[str | int]) -> dict[str, tuple[Access, ...]]:
        """`access` for several issues, by the id or key you gave. It reads 100 issues in one request.

        Everything is read after the call starts, so a change made before it is always seen. An
        error is raised for the whole call.
        """
        names = _issue_names(issues)
        return _Reading(self).issues(names) if names else {}

    def comments(self, issue: str | int) -> dict[str, tuple[Access, ...]]:
        """The levels a reader must pass to read each comment on the issue, by the comment's id.

        They are the issue's own, and one more for a comment that is shown to a group or a project
        role only. Index such a comment in chunks of its own, never in the issue's text.
        """
        (name,) = _issue_names([issue])
        return _Reading(self).comments(name)

    def _ask(self, method: str, path: str, **arguments: Any) -> Mapping[str, Any]:
        """The JSON object Jira answers at `path` of the API v3. HTTP 404 raises `_Gone`."""
        send = getattr(self.client, method)
        response = send(f"{self.base_url}/rest/api/3{path}", headers={"Accept": "application/json"}, **arguments)
        if response.status_code == 404:
            raise _Gone(path)
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError(f"Jira answered {path} with HTTP {response.status_code}, not 200")
        body = response.json()
        if not isinstance(body, Mapping):
            raise ValueError(f"Jira answered {path} with {type(body).__name__}, not a JSON object")
        return body

    def _get(self, path: str, **params: str | int) -> Mapping[str, Any]:
        return self._ask("get", path, params=params)

    def _listed(self, path: str, key: str, **params: str | int) -> list[Mapping[str, Any]]:
        """Every entry of the list under `key` at `path`, across all pages."""
        found: list[Mapping[str, Any]] = []
        while True:
            body = self._get(path, startAt=len(found), maxResults=100, **params)
            entries, total = body.get(key), body.get("total")
            if not isinstance(entries, list):
                raise ValueError(f"Jira answered {path} without a list of {key}")
            found += entries
            if body.get("isLast") is True or (isinstance(total, int) and len(found) >= total):
                return found
            if not entries:
                raise ValueError(f"Jira answered {path} with an empty page before the last one")


def _issue_names(issues: Iterable[str | int]) -> list[str]:
    if isinstance(issues, str):
        raise TypeError("issues must be a collection of ids or keys, not a single string")
    names = list(dict.fromkeys(str(i) for i in issues))
    for name in names:
        if not name or not name.isascii() or not name.replace("-", "").replace("_", "").isalnum():
            raise ValueError(f"an issue is named by its id or key, such as 10001 or EX-1, not {name!r}")
    return names


class _Reading:
    """One call's answers: each project, role and level is read at most once, and never kept for the next call."""

    def __init__(self, acl: JiraACL) -> None:
        self.acl = acl
        self.projects: dict[str, _Project | None] = {}
        self.members: dict[str, list[Mapping[str, Any]]] = {}  # of each security level
        self.roles: dict[tuple[str, str], Access] = {}  # by project and role
        self.applications: dict[str, Access] = {}
        self.fields = list(_FIELDS)
        try:
            allowed = _mapping(acl._get("/mypermissions", permissions="ADMINISTER").get("permissions"))
        except _Gone:
            raise ValueError("Jira is not at base_url (HTTP 404): check the site's address") from None
        if _mapping(allowed.get("ADMINISTER")).get("havePermission") is not True:
            raise ValueError(
                "these credentials do not have the global permission Administer Jira, or are no longer valid: "
                "Jira would not show them who is in a security level"
            )

    def issues(self, names: list[str]) -> dict[str, tuple[Access, ...]]:
        found: dict[str, tuple[Access, ...]] = {}
        for start in range(0, len(names), _BATCH):
            batch = names[start : start + _BATCH]
            bodies = self.read(batch)
            for name in batch:
                body = bodies.get(name)
                found[name] = (_NOBODY,) if body is None else self.levels(name, body)
        return found

    def read(self, names: list[str]) -> dict[str, Mapping[str, Any]]:
        """The issues Jira shows, by name, with every field that the rules about them mention."""
        while True:
            bodies = self.fetch(names)
            missing = {
                field
                for name, body in bodies.items()
                for holder in self.holders(name, body)
                if holder.get("type") in ("userCustomField", "groupCustomField")
                and (field := _text(holder.get("value"))) is not None
                and field not in self.fields
            }
            if not missing:
                return bodies
            self.fields += sorted(missing)  # read again, so that one answer holds all of an issue

    def fetch(self, names: list[str]) -> dict[str, Mapping[str, Any]]:
        asked = {"issueIdsOrKeys": names, "fields": self.fields, "fieldsByKeys": False}
        try:
            body = self.acl._ask("post", "/issue/bulkfetch", json=asked)
        except _Gone:  # it leaves out issues it cannot show, so this is not about them
            raise ValueError("Jira answered /issue/bulkfetch with HTTP 404: check base_url") from None
        issues, errors = body.get("issues"), body.get("issueErrors")
        if not isinstance(issues, list):
            raise ValueError("Jira answered /issue/bulkfetch without a list of issues")
        if errors:
            failed = ", ".join(str(_mapping(e).get("id")) for e in errors) if isinstance(errors, list) else errors
            raise ValueError(f"Jira could not read these issues now, so try again: {failed}")
        known: dict[str, Mapping[str, Any]] = {}
        for issue in map(_mapping, issues):
            known |= {name: issue for key in ("id", "key") if (name := _id(issue.get(key))) is not None}
        found: dict[str, Mapping[str, Any]] = {}
        for name in names:
            if name in known:
                found[name] = known[name]
            elif not name.isdigit():  # a moved issue is answered under its new key, so ask by the old one
                try:
                    found[name] = self.acl._get(f"/issue/{quote(name, safe='')}", fields=",".join(self.fields))
                except _Gone:
                    continue
        return found

    def holders(self, name: str, body: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        """Every holder that the rules about this issue name, for its project and its security level."""
        project, level = self.place(name, body)
        rules = self.project(project)
        if rules is None:
            return []
        return [*rules.holders, *([] if level is None else self.level(level))]

    def place(self, name: str, body: Mapping[str, Any]) -> tuple[str, str | None]:
        """The ids of the issue's project and of its security level, if it has one."""
        fields = _mapping(body.get("fields"))
        project = _id(_mapping(fields.get("project")).get("id"))
        if project is None:
            raise ValueError(f"Jira answered issue {name} without the project it is in")
        security = fields.get("security")
        if security is None:
            rules = self.project(project)
            if "security" not in fields and rules is not None and rules.has_levels:
                raise ValueError(f"Jira answered issue {name} without saying whether it has a security level")
            return project, None
        level = _id(_mapping(security).get("id"))
        if level is None:
            raise ValueError(f"Jira answered issue {name} with a security level that has no id")
        return project, level

    def levels(self, name: str, body: Mapping[str, Any]) -> tuple[Access, ...]:
        project, level = self.place(name, body)
        rules = self.project(project)
        if rules is None:
            return (_NOBODY,)
        fields = _mapping(body.get("fields"))
        found = [self.allowed(rules.holders, project, rules, fields)]
        if level is not None:
            found.append(self.allowed(self.level(level), project, rules, fields))
        return tuple(found)

    def allowed(
        self, holders: Iterable[Mapping[str, Any]], project: str, rules: _Project, fields: Mapping[str, Any]
    ) -> Access:
        holders = list(holders)
        roles: dict[str, Access] = {}
        applications: dict[str, Access] = {}
        for holder in holders:
            kind, name = holder.get("type"), _id(holder.get("value")) or _id(holder.get("parameter"))
            if kind == "projectRole" and name is not None:
                roles[name] = self.role(project, name)
            elif kind == "applicationRole" and name is not None:
                applications[name] = self.application(name)
        return holder_access(
            holders,
            fields,
            lead=rules.lead,
            roles=roles,
            applications=applications,
            class_prefix=self.acl.class_prefix,
            anonymous=self.acl.anonymous,
        )

    def project(self, project: str) -> _Project | None:
        """Who may browse the project, or None when nobody may through this module."""
        if project not in self.projects:
            try:
                self.projects[project] = self.read_project(project)
            except _Gone:
                self.projects[project] = None
        return self.projects[project]

    def read_project(self, project: str) -> _Project | None:
        path = f"/project/{quote(project, safe='')}"
        body = self.acl._get(path, expand="lead")
        if body.get("style") != "classic" or body.get("archived") is True or body.get("deleted") is True:
            return None
        grants = self.acl._get(f"{path}/permissionscheme", expand="permissions").get("permissions")
        if not isinstance(grants, list):
            raise ValueError(f"Jira answered {path}/permissionscheme without its permissions")
        holders = tuple(_mapping(g.get("holder")) for g in map(_mapping, grants) if g.get("permission") == _BROWSE)
        try:
            self.acl._get(f"{path}/issuesecuritylevelscheme")
        except _Gone:
            has_levels = False
        else:
            has_levels = True
        return _Project(holders, _text(_mapping(body.get("lead")).get("accountId")), has_levels)

    def level(self, level: str) -> list[Mapping[str, Any]]:
        if level not in self.members:
            try:
                entries = self.acl._listed("/issuesecurityschemes/level/member", "values", levelId=level)
            except _Gone:
                entries = []  # a level without members lets in nobody
            self.members[level] = [
                _mapping(entry.get("holder"))
                for entry in map(_mapping, entries)
                if _id(entry.get("issueSecurityLevelId")) == level
            ]
        return self.members[level]

    def role(self, project: str, role: str) -> Access:
        if (project, role) not in self.roles:
            try:
                body = self.acl._get(f"/project/{quote(project, safe='')}/role/{quote(role, safe='')}")
            except _Gone:
                self.roles[project, role] = _NOBODY
            else:
                actors = body.get("actors")
                entries = [_mapping(a) for a in actors] if isinstance(actors, list) else []
                self.roles[project, role] = Access(
                    {name for a in entries for name in _ids(a.get("actorUser"), "accountId")},
                    {name for a in entries for name in _ids(a.get("actorGroup"), "groupId")},
                )
        return self.roles[project, role]

    def application(self, key: str) -> Access:
        if key not in self.applications:
            try:
                body = self.acl._get(f"/applicationrole/{quote(key, safe='')}")
            except _Gone:
                self.applications[key] = _NOBODY
            else:
                self.applications[key] = Access(groups=_ids(body.get("groupDetails"), "groupId"))
        return self.applications[key]

    def comments(self, name: str) -> dict[str, tuple[Access, ...]]:
        body = self.read([name]).get(name)
        if body is None:
            return {}
        levels = self.levels(name, body)
        project, _ = self.place(name, body)
        issue = _id(body.get("id")) or name
        try:
            entries = self.acl._listed(f"/issue/{quote(issue, safe='')}/comment", "comments")
        except _Gone:
            return {}
        found: dict[str, tuple[Access, ...]] = {}
        for comment in map(_mapping, entries):
            comment_id = _id(comment.get("id"))
            if comment_id is None:
                raise ValueError(f"Jira answered issue {name} with a comment that has no id")
            shown_to = comment.get("visibility")
            found[comment_id] = levels if shown_to is None else (*levels, self.shown_to(project, _mapping(shown_to)))
        return found

    def shown_to(self, project: str, visibility: Mapping[str, Any]) -> Access:
        kind = visibility.get("type")
        if kind == "group":
            group = _text(visibility.get("identifier"))
            return _NOBODY if group is None else Access(groups=[group])
        if kind == "role":
            # A role is named here, and the project says which id has that name.
            try:
                names = self.acl._get(f"/project/{quote(project, safe='')}/role")
            except _Gone:
                return _NOBODY
            link = _text(names.get(_text(visibility.get("value")) or ""))
            return _NOBODY if link is None else self.role(project, link.rstrip("/").rsplit("/", 1)[-1])
        return _NOBODY
