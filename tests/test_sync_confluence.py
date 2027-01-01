"""The Confluence connector, against a small model of a Confluence site.

`Site` holds the facts (who is in which group, what each space and page allows) and answers two
ways: `may_read` decides from the facts, and `get` serves them in the response shapes Atlassian
documents for the REST API v2, the only thing the connector sees.
"""

from __future__ import annotations

import random
from urllib.parse import quote

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from wardowl import AnyOf, Document, Hit, InMemoryBackend, MetadataACLAuthorizer, PermissionedRetriever, Subject
from wardowl.sync import Access, AccessLevels
from wardowl.sync.confluence import USER_CLASSES, ConfluenceACL, restriction_access, space_access

BASE = "https://example.atlassian.net/wiki"
SEGMENTS = {
    "pages": "page",
    "blogposts": "blogpost",
    "whiteboards": "whiteboard",
    "databases": "database",
    "folders": "folder",
    "embeds": "embed",
}
VIEWER, COMMENTER = "role-viewer", "role-without-view"
ROLES = [
    {"id": VIEWER, "type": "SYSTEM", "name": "Viewer", "spacePermissions": ["read/space", "create/comment"]},
    {"id": COMMENTER, "type": "CUSTOM", "name": "Odd", "spacePermissions": ["create/comment"]},
]
EVERYONE = Access(everyone=True)
NOBODY = (Access(),)


class HTTPError(Exception):
    pass


class Response:
    def __init__(self, body, status_code=200):
        self.body, self.status_code = body, status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(self.status_code)

    def json(self):
        return self.body


class Site:
    """A Confluence site: its facts, and the API's answers about them, two entries to a page."""

    def __init__(self, mode="ROLES", page_size=2):
        self.mode = mode
        self.page_size = page_size
        self.members = {}  # user -> group ids and class ids
        self.spaces = {}  # id -> {"viewers": principals, "old": principals, "others": principals}
        self.items = {}  # (kind, id) -> facts
        self.answers = {}  # path -> Response, instead of the site's own answer
        self.requests = []

    def space(self, space_id="1", viewers=(("group", "g-staff"),), by_permission=(), others=()):
        """`viewers` may view it through a role, and `by_permission` through a permission given one by one."""
        self.spaces[space_id] = {"viewers": viewers, "by_permission": by_permission, "others": others}

    def item(self, item_id, parent=None, view=None, entries=(), state=None, kind="page", space="1", **facts):
        """`view` lists who may view a restricted item; `entries` are kept on it whatever its state."""
        self.items[kind, str(item_id)] = {
            "space": space,
            "parent": parent,
            "state": state or ("OPEN" if view is None else "VIEW_RESTRICTED"),
            "view": view,
            "entries": [*(view or ()), *entries],
            "status": "current",
            "hidden": False,
            **facts,
        }

    # ---- what is true

    def matches(self, user, principals):
        ids = {user, *self.members.get(user, ())}
        return any(name in ids for _, name, *_ in principals)

    def may_read(self, user, key):
        space = self.spaces[self.items[key]["space"]]
        through_roles = self.mode != "PRE_ROLES" and self.matches(user, space["viewers"])
        one_by_one = self.mode != "ROLES" and self.matches(user, space["by_permission"])
        return (through_roles or one_by_one) and self.passes(user, key)

    def passes(self, user, key):
        item = self.items[key]
        if item["hidden"] or item["status"] not in ("current", "archived"):
            return False
        if item["state"] == "VIEW_RESTRICTED" and not self.matches(user, item["entries"]):
            return False
        return item["parent"] is None or self.passes(user, item["parent"])

    # ---- what the API answers

    def get(self, url, params=None, headers=None):
        assert url.startswith(f"{BASE}/api/v2/") and headers == {"Accept": "application/json"}
        path = url[len(f"{BASE}/api/v2") :]
        self.requests.append(path)
        if path in self.answers:
            return self.answers[path]
        first, *rest = path[1:].split("/")
        if first == "space-role-mode":
            return Response({"mode": self.mode})
        if first == "space-roles":
            return self.listed(path, ROLES, params)
        if first == "spaces":
            space = self.spaces.get(rest[0])
            if space is None:
                return Response({"errors": [{"status": 404, "code": "NOT_FOUND"}]}, 404)
            if rest[1] == "permissions":
                return self.listed(path, self.permissions(space), params)
            return self.listed(path, self.assignments(space), params)
        item = self.items.get((SEGMENTS[first], rest[0]))
        if item is None or item["hidden"]:
            return Response({"errors": [{"status": 404, "code": "NOT_FOUND"}]}, 404)
        if rest[1:] == ["restriction-state"]:
            assert first != "embeds"
            return Response({"state": item["state"]})
        if rest[1:] == ["permissions"]:
            return self.listed(path, [self.entry(*e) for e in item["entries"]], params)
        body = {"id": rest[0], "status": item["status"], "title": "A title", "spaceId": item["space"]}
        if first != "blogposts":
            parent = item["parent"]
            body |= {"parentType": parent and parent[0], "parentId": parent and parent[1]}
        return Response(body)

    def listed(self, path, entries, params):
        start = int(params.get("cursor", "a+b/0=").removeprefix("a+b/").removesuffix("="))
        end = start + min(self.page_size, params["limit"])
        links = {"base": BASE}
        if end < len(entries):
            links["next"] = f"/wiki/api/v2{path}?limit={params['limit']}&cursor={quote(f'a+b/{end}=', safe='+')}"
        return Response({"results": entries[start:end], "_links": links})

    @staticmethod
    def entry(kind, name, operation="read"):
        return {"operation": operation, "principal": {"principalType": kind, "principalId": name}}

    @staticmethod
    def permissions(space):
        found = []
        for number, (kind, name) in enumerate(space["by_permission"]):
            for key, target in (("create", "page"), ("read", "space")):
                found.append(
                    {
                        "id": f"{number}{key}",
                        "principal": {"type": kind, "id": name},
                        "operation": {"key": key, "targetType": target},
                    }
                )
        found += [
            {"id": "x", "principal": {"type": k, "id": n}, "operation": {"key": "read", "targetType": "page"}}
            for k, n in space["others"]
        ]
        return found

    @staticmethod
    def assignments(space):
        types = {"user": "USER", "group": "GROUP", "class": "ACCESS_CLASS"}
        return [
            {"principal": {"principalType": types[kind], "principalId": name}, "roleId": role}
            for role, principals in ((VIEWER, space["viewers"]), (COMMENTER, space["others"]))
            for kind, name in principals
        ]


def small_site(**kwargs):
    """A space for staff, an open page 10, page 11 below it for HR, and page 12 below that."""
    site = Site(**kwargs)
    site.space()
    site.item(10)
    site.item(11, ("page", "10"), view=[("group", "g-hr")])
    site.item(12, ("page", "11"))
    return site


def levels(site, content_id, kind="page", **kwargs):
    return ConfluenceACL(site, BASE, **kwargs).access(content_id, kind)


STAFF = Access(groups=["g-staff"])
HR = Access(groups=["g-hr"])


# ---- the rules, one by one -----------------------------------------------------------------------


def test_an_open_page_is_read_by_whoever_may_view_its_space():
    assert levels(small_site(), 10) == (STAFF,)


def test_a_restricted_page_needs_the_space_and_the_restriction_and_so_does_everything_below_it():
    assert levels(small_site(), 11) == (STAFF, HR)
    assert levels(small_site(), "12") == (STAFF, HR)


def test_each_restricted_item_above_a_page_is_a_level_of_its_own():
    site = small_site()
    site.item(20, ("page", "12"), view=[("user", "ann")], kind="folder")
    site.item(21, ("folder", "20"), kind="whiteboard")
    site.item(22, ("whiteboard", "21"), view=[("user", "ann"), ("group", "g-eng")], kind="database")
    site.item(23, ("database", "22"))
    assert levels(site, 23) == (STAFF, Access(["ann"], ["g-eng"]), Access(["ann"]), HR)


@pytest.mark.parametrize("state", ["OPEN", "EDIT_RESTRICTED"])
def test_entries_on_a_page_whose_viewing_is_open_change_nothing(state):
    site = small_site()
    site.item(13, state=state, entries=[("user", "ann"), ("group", "g-hr", "update")])
    assert levels(site, 13) == (STAFF,)
    assert "/pages/13/permissions" not in site.requests


def test_whoever_may_edit_a_restricted_page_may_view_it():
    site = small_site()
    site.item(13, view=[("user", "ann", "update"), ("group", "g-hr", "read"), ("user", "bob", "read")])
    assert levels(site, 13) == (STAFF, Access(["ann", "bob"], ["g-hr"]))


def test_a_page_restricted_to_nobody_is_read_by_nobody():
    site = small_site()
    site.item(13, view=[])
    assert levels(site, 13) == (STAFF, Access())


def test_a_smart_link_has_no_restriction_of_its_own_but_passes_on_what_is_above_it():
    site = small_site()
    site.item(30, ("page", "11"), kind="embed")
    site.item(31, ("embed", "30"))
    assert levels(site, 31) == (STAFF, HR)
    assert not any(r.startswith("/embeds/30/") for r in site.requests)  # those endpoints do not exist


def test_a_blog_post_is_in_no_tree():
    site = small_site()
    site.item(40, view=[("group", "g-hr")], kind="blogpost")
    assert levels(site, 40, "blogpost") == (STAFF, HR)


@pytest.mark.parametrize("status", ["draft", "trashed", "deleted", "historical", None])
def test_content_that_is_not_published_is_read_by_nobody(status):
    site = small_site()
    site.item(13, status=status)
    site.item(14, ("page", "13"))
    assert levels(site, 13) == levels(site, 14) == NOBODY


def test_an_archived_page_keeps_its_readers():
    site = small_site()
    site.item(13, status="archived")
    assert levels(site, 13) == (STAFF,)


def test_content_that_is_gone_or_below_something_out_of_sight_is_read_by_nobody():
    site = small_site()
    assert levels(site, 99) == NOBODY
    site.item(13, ("page", "98"))
    assert levels(site, 13) == NOBODY
    site.items["page", "11"]["hidden"] = True
    assert levels(site, 12) == NOBODY


@pytest.mark.parametrize("path", ["/pages/11/restriction-state", "/pages/11/permissions", "/spaces/1/role-assignments"])
def test_an_answer_that_goes_away_while_it_is_read_leaves_nobody(path):
    site = small_site()
    site.answers[path] = Response({}, 404)
    assert AccessLevels().authorizer().check(
        Subject("ann", ["g-staff", "g-hr"]), [Hit("d", "t", 1.0, AccessLevels().with_access({}, levels(site, 12)))]
    ) == [False]


@pytest.mark.parametrize("state", ["COMMENT_RESTRICTED", None, "open", 3])
def test_a_restriction_state_it_does_not_know_lets_in_nobody(state):
    site = small_site()
    site.answers["/pages/11/restriction-state"] = Response({"state": state})
    assert levels(site, 12) == (STAFF, Access())
    assert restriction_access(state, [Site.entry("user", "ann")]) == Access()


@pytest.mark.parametrize("parent", [("slide", "11"), (None, "11"), ("page", "../spaces"), ("page", "")])
def test_a_parent_it_does_not_know_leaves_nobody(parent):
    site = small_site()
    site.item(13, parent)
    assert levels(site, 13) == NOBODY
    assert [r for r in site.requests if r.startswith("/pages/")] == ["/pages/13", "/pages/13/restriction-state"]


def test_content_listed_in_another_space_than_the_item_above_it_is_read_by_nobody():
    site = small_site()
    site.space("2", viewers=[("user", "bob")])
    site.item(13, ("page", "11"), space="2")
    assert levels(site, 13) == NOBODY


def test_a_restriction_with_entries_it_cannot_read_lets_in_only_the_others():
    entries = [
        Site.entry("user", "ann"),
        Site.entry("user", ""),
        Site.entry("group", "  "),
        Site.entry("team", "t-1"),
        Site.entry(["user"], "bob"),
        Site.entry("user", "eve", "comment"),
        Site.entry("user", None),
        {"operation": "read"},
        {"operation": "read", "principal": "ann"},
        "ann",
        None,
    ]
    assert restriction_access("VIEW_RESTRICTED", entries) == Access(["ann"])


# ---- spaces --------------------------------------------------------------------------------------


def test_before_roles_a_space_is_viewed_through_its_permissions_only():
    site = small_site(mode="PRE_ROLES")
    site.space(viewers=[("user", "eve")], by_permission=[("user", "ann"), ("group", "g-old")], others=[("user", "bob")])
    assert levels(site, 10) == (Access(["ann"], ["g-old"]),)
    assert not {"/space-roles", "/spaces/1/role-assignments"} & set(site.requests)


def test_while_a_site_moves_to_roles_both_count():
    site = small_site(mode="ROLES_TRANSITION")
    site.space(viewers=[("user", "eve")], by_permission=[("user", "ann"), ("group", "g-old")], others=[("user", "bob")])
    assert levels(site, 10) == (Access(["ann", "eve"], ["g-old"]),)


def test_on_a_site_with_roles_alone_what_is_left_of_the_old_permissions_does_not_count():
    site = small_site()
    site.space(viewers=[("user", "eve")], by_permission=[("user", "ann"), ("group", "g-old")], others=[("user", "bob")])
    assert levels(site, 10) == (Access(["eve"]),)
    assert "/spaces/1/permissions" not in site.requests


def test_classes_of_users_become_groups_of_their_own():
    site = small_site()
    site.space(viewers=[("class", c) for c in sorted(USER_CLASSES)])
    assert levels(site, 10) == (Access(groups=[f"class:{c}" for c in USER_CLASSES]),)
    assert levels(site, 10, class_prefix="class/") == (Access(groups=[f"class/{c}" for c in USER_CLASSES]),)


def test_anonymous_access_counts_only_when_asked():
    site = small_site()
    site.space(viewers=[("class", "anonymous-users"), ("user", "ann")])
    assert levels(site, 10) == (Access(["ann"]),)
    assert levels(site, 10, anonymous=True) == (Access(["ann"], everyone=True),)
    assert levels(site, 11, anonymous=True) == (Access(["ann"], everyone=True), HR)  # the restriction still holds


def test_a_space_with_grants_it_cannot_read_lets_in_only_the_others():
    viewing = {"key": "read", "targetType": "space"}
    permissions = [
        {"principal": {"type": "user", "id": "ann"}, "operation": viewing},
        {"principal": {"type": "role", "id": "all-licensed-users"}, "operation": viewing},
        {"principal": {"type": "user", "id": ""}, "operation": viewing},
        {"principal": {"type": "user", "id": "bob"}, "operation": {"key": "read"}},
        {"principal": {"type": "user", "id": "bob"}, "operation": {"key": "administer", "targetType": "space"}},
        {"principal": {"type": "user", "id": "bob"}},
        None,
    ]
    assignments = [
        {"principal": {"principalType": "USER", "principalId": "eve"}, "roleId": VIEWER},
        {"principal": {"principalType": "USER", "principalId": "bob"}, "roleId": "role-gone"},
        {"principal": {"principalType": "USER", "principalId": "bob"}, "roleId": None},
        {"principal": {"principalType": "USER", "principalId": "bob"}},
        {"principal": {"principalType": "ACCESS_CLASS", "principalId": "everybody-else"}, "roleId": VIEWER},
        {"principal": {"principalType": "TEAM", "principalId": "t-1"}, "roleId": VIEWER},
        {"principal": {"principalType": "GROUP", "principalId": " "}, "roleId": VIEWER},
        "bob",
    ]
    roles = [*ROLES, {"id": None, "spacePermissions": ["read/space"]}, {"id": "role-gone"}, "odd"]
    roles.append({"id": "role-gone", "spacePermissions": "read/space"})
    assert space_access(permissions, assignments, roles) == Access(["ann", "eve"])
    assert space_access() == Access()


# ---- reading the API -----------------------------------------------------------------------------


def test_every_page_of_every_list_is_read():
    site = small_site(page_size=1)
    people = [("user", f"u{n}") for n in range(7)]
    site.space(viewers=[*people, ("group", "g-staff")])
    site.item(13, view=people)
    everyone_named = {name for _, name in people}
    assert levels(site, 13) == (Access(everyone_named, ["g-staff"]), Access(everyone_named))


def test_one_call_reads_each_space_and_item_once_and_the_next_call_reads_them_again():
    site = small_site(page_size=250)
    confluence = ConfluenceACL(site, BASE)
    assert confluence.access_many([12, "11", 10, 12]) == {"12": (STAFF, HR), "11": (STAFF, HR), "10": (STAFF,)}
    assert len(site.requests) == len(set(site.requests))
    site.items["page", "10"].update(state="VIEW_RESTRICTED", entries=[("user", "ann")])
    assert confluence.access(12) == (STAFF, HR, Access(["ann"]))
    assert confluence.access_many([]) == {}


def test_an_error_is_raised_and_names_the_content():
    site = small_site()
    site.answers["/pages/10/restriction-state"] = Response({}, 429)
    with pytest.raises(HTTPError) as error:
        ConfluenceACL(site, BASE).access_many([12])
    assert error.value.__notes__ == ["while reading who may read page 12 in Confluence"]


@pytest.mark.parametrize("path", ["/space-role-mode", "/space-roles"])
def test_a_wrong_address_is_an_error_not_a_site_without_readers(path):
    site = small_site()
    site.answers[path] = Response({}, 404)
    with pytest.raises(ValueError, match="base_url ends in /wiki"):
        levels(site, 10)


@pytest.mark.parametrize(
    ("path", "answer"),
    [
        ("/space-role-mode", Response({"mode": "ROLES_V2"})),
        ("/space-role-mode", Response([])),
        ("/space-role-mode", Response("<html>Log in</html>", 302)),
        ("/space-role-mode", Response({"mode": "ROLES"}, 206)),
        ("/space-roles", Response({"_links": {}})),
        ("/spaces/1/role-assignments", Response({"results": {}, "_links": {}})),
        ("/pages/10", Response({"id": "10", "status": "current", "parentId": None})),
        ("/pages/10", Response({"id": "10", "status": "current", "parentId": None, "spaceId": "1/permissions"})),
        ("/pages/10", Response({"id": "10", "status": "current", "spaceId": "1"})),
    ],
)
def test_an_answer_it_cannot_read_is_an_error(path, answer):
    site = small_site()
    site.answers[path] = answer
    with pytest.raises(ValueError, match="Confluence"):
        levels(site, 10)


@pytest.mark.parametrize(
    "following",
    ["/wiki/api/v2/space-roles?limit=250", "https://evil.example/?cursor=c0", "?cursor="],
)
def test_a_link_to_more_results_never_leaves_the_site_and_never_loops(following):
    site = small_site()
    site.answers["/space-roles"] = Response({"results": ROLES, "_links": {"next": following}})
    with pytest.raises(ValueError, match="leads nowhere new"):
        levels(site, 10)
    assert len(site.requests) <= 3


def test_items_that_are_above_each_other_are_an_error():
    site = small_site()
    site.item(13, ("page", "14"))
    site.item(14, ("page", "13"))
    with pytest.raises(ValueError, match="above itself"):
        levels(site, 13)


@pytest.mark.parametrize("content_id", ["", "1/../../spaces/1", "12?status=draft", "٣", -1, None, True])
def test_a_content_id_is_a_number(content_id):
    site = small_site()
    with pytest.raises(ValueError, match="is a number"):
        levels(site, content_id)
    assert site.requests == []


def test_arguments_that_cannot_be_meant_are_refused():
    site = small_site()
    with pytest.raises(ValueError, match="kind must be one of"):
        levels(site, 10, "comment")
    with pytest.raises(TypeError, match="not a single string"):
        ConfluenceACL(site, BASE).access_many("12")
    with pytest.raises(ValueError, match="base_url"):
        ConfluenceACL(site, "example.atlassian.net/wiki")
    with pytest.raises(ValueError, match="class_prefix"):
        ConfluenceACL(site, BASE, class_prefix="")


def test_it_reads_through_httpx():
    httpx = pytest.importorskip("httpx")
    site = small_site()

    def handler(request):
        url = str(request.url.copy_with(query=None))
        answer = site.get(url, dict(request.url.params, limit=250), {"Accept": request.headers["accept"]})
        return httpx.Response(answer.status_code, json=answer.body)

    with httpx.Client(transport=httpx.MockTransport(handler), auth=("indexer@example.com", "token")) as client:
        assert ConfluenceACL(client, BASE + "/").access(12) == (STAFF, HR)
        assert ConfluenceACL(client, BASE).access(99) == NOBODY
        site.answers["/pages/12"] = Response({}, 503)
        with pytest.raises(httpx.HTTPStatusError):
            ConfluenceACL(client, BASE).access(12)


# ---- against the model ---------------------------------------------------------------------------

USERS = ["ann", "bob", "cat", "dan", "guest", "stranger"]
GROUPS = ["g-staff", "g-hr", "g-eng", "g-all"]


def some(rng, kinds, most):
    pool = [(kind, name) for kind, names in kinds.items() for name in names]
    return rng.sample(pool, rng.randint(0, most))


def random_site(rng):
    site = Site(rng.choice(["PRE_ROLES", "ROLES_TRANSITION", "ROLES"]), page_size=rng.randint(1, 4))
    for user in USERS:
        site.members[user] = {g for g in GROUPS if rng.random() < 0.4 and user != "stranger"}
        if user not in ("guest", "stranger"):
            site.members[user].add("all-licensed-users")
    principals = {"user": USERS[:5], "group": GROUPS}
    for space_id in ("1", "2"):
        site.space(
            space_id,
            viewers=some(rng, {**principals, "class": ["all-licensed-users"]}, 4),
            by_permission=some(rng, principals, 4),
            others=some(rng, principals, 3),
        )
    for number in range(100, 100 + rng.randint(3, 12)):
        above = [k for k in site.items if k[0] != "blogpost"]
        parent = rng.choice(above) if above and rng.random() < 0.8 else None
        kind = rng.choice(["page"] * 6 + ["folder", "whiteboard", "database", "embed"])
        if parent is None and rng.random() < 0.2:
            kind = "blogpost"
        entries = [(*p, rng.choice(["read", "update"])) for p in some(rng, principals, 4)]
        state = "OPEN" if kind == "embed" else rng.choice(["OPEN", "EDIT_RESTRICTED", "VIEW_RESTRICTED"])
        site.item(
            number,
            parent,
            kind=kind,
            state=state,
            entries=entries,
            space=site.items[parent]["space"] if parent else rng.choice(["1", "2"]),
            status=rng.choices(["current", "archived", "trashed", "draft"], [20, 2 * (kind != "blogpost"), 1, 1])[0],
            hidden=rng.random() < 0.04,
        )
    return site


def subject_of(site, user):
    names = site.members[user]
    return Subject(user, {f"class:{n}" if n in USER_CLASSES else n for n in names})


@settings(max_examples=300, deadline=None)
@given(st.integers(0, 2**32), st.integers(1, 5))
def test_readers_are_the_ones_the_site_lets_in(seed, count):
    site = random_site(random.Random(seed))  # noqa: S311
    confluence, acl = ConfluenceACL(site, BASE), AccessLevels(count)
    hits, expected = [], []
    for kind in SEGMENTS.values():
        ids = [item_id for k, item_id in site.items if k == kind]
        for item_id, found in confluence.access_many(ids, kind).items():
            hits.append(Hit(f"{kind}/{item_id}", "text", 1.0, acl.with_access({"exact": acl.fits(found)}, found)))
            expected.append([site.may_read(user, (kind, item_id)) for user in USERS])
    for column, user in enumerate(USERS):
        subject = subject_of(site, user)
        for hit, truth, allowed in zip(hits, expected, acl.authorizer().check(subject, hits), strict=True):
            assert truth[column] or not allowed, f"{user} reads {hit.id} and the site forbids it"
            if hit.metadata["exact"]:
                assert allowed == truth[column], f"{user} cannot read {hit.id} and the site allows it"
        assert not any(MetadataACLAuthorizer().check(subject, hits))


def test_a_search_returns_what_the_site_lets_each_user_read():
    site = random_site(random.Random(7))  # noqa: S311
    acl = AccessLevels(6)
    pages = [item_id for kind, item_id in site.items if kind == "page"]
    found = ConfluenceACL(site, BASE).access_many(pages)
    assert all(acl.fits(access) for access in found.values())
    backend = InMemoryBackend()
    backend.add([Document(i, f"holiday plan {i}", acl.with_access({}, access)) for i, access in found.items()])
    backend.add([Document("plain", "holiday plan", {"allowed_users": ["guest"], "allowed_groups": []})])
    retriever = PermissionedRetriever(backend, AnyOf(MetadataACLAuthorizer(), acl.authorizer()), strategy="prefilter")
    read = 0
    for user in USERS:
        ids = {hit.id for hit in retriever.retrieve("holiday plan", subject_of(site, user), k=50).hits}
        expected = {i for i in pages if site.may_read(user, ("page", i))} | ({"plain"} if user == "guest" else set())
        assert ids == expected
        read += len(ids)
    assert read > 5
