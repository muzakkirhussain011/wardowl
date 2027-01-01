"""The Jira connector, against a small model of a Jira site.

`Site` holds the facts (who is in which group and role, what each project, level and comment allows)
and answers two ways: `may_read` decides from the facts, and `get` and `post` serve them in the
response shapes Atlassian documents for the REST API v3, the only thing the connector sees.
"""

from __future__ import annotations

import random

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from wardowl import Document, InMemoryBackend, PermissionedRetriever, Subject
from wardowl.sync import Access, AccessLevels
from wardowl.sync.jira import JiraACL, holder_access

BASE = "https://example.atlassian.net"
NOBODY = (Access(),)
LOGGED_IN = "class:logged-in"
PEOPLE_FIELD, GROUP_FIELD = "customfield_10100", "customfield_10200"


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


GONE = Response({"errorMessages": ["It does not exist or you do not have permission to see it."]}, 404)


class Site:
    """A Jira site: its facts, and the API's answers about them, two entries to a page."""

    def __init__(self, page_size=2):
        self.page_size = page_size
        self.groups = {}  # user -> group ids
        self.applications = {"jira-software": ["g-software"]}
        self.projects = {}
        self.levels = {}  # id -> holders
        self.issues = {}  # id -> facts
        self.comments = {}  # issue id -> comments
        self.administers = True
        self.failing = []  # issues Jira cannot read right now
        self.answers = {}  # path -> Response, instead of the site's own answer
        self.requests = []

    def project(self, number=1, browse=(("group", "g-staff"),), lead="lea", roles=None, secured=True, **facts):
        self.projects[str(number)] = {
            "browse": list(browse),
            "lead": lead,
            "roles": roles or {},  # id -> (name, users, groups)
            "secured": secured,
            "style": "classic",
            "archived": False,
            **facts,
        }

    def issue(self, number, project=1, level=None, **facts):
        self.issues[str(number)] = {
            "key": f"EX-{number}",
            "project": str(project),
            "level": level,
            "assignee": None,
            "reporter": "rae",
            "people": None,
            "picked": None,
            "hidden": False,
            **facts,
        }

    # ---- what is true

    def holds(self, user, holders, issue):
        mine, project = self.groups.get(user, ()), self.projects[issue["project"]]
        for kind, *rest in holders:
            name = rest[0] if rest else None
            if kind == "role":
                _, users, groups = project["roles"].get(name, ("", (), ()))
                yes = user in users or any(g in mine for g in groups)
            else:
                yes = {
                    "user": lambda name=name: user == name,
                    "group": lambda name=name: name in mine,
                    "application": lambda name=name: any(g in mine for g in self.applications.get(name, ())),
                    "logged-in": lambda: True,
                    "anyone": lambda: True,
                    "assignee": lambda: user == issue["assignee"],
                    "reporter": lambda: user == issue["reporter"],
                    "lead": lambda: user == project["lead"],
                    "people-field": lambda: user in (issue["people"] or ()),
                    "group-field": lambda: any(g in mine for g in issue["picked"] or ()),
                    "portal": lambda: False,
                }[kind]()
            if yes:
                return True
        return False

    def may_read(self, user, number, comment=None):
        issue = self.issues[str(number)]
        project = self.projects[issue["project"]]
        if issue["hidden"] or project["style"] != "classic" or project["archived"]:
            return False
        if not self.holds(user, project["browse"], issue):
            return False
        if issue["level"] is not None and not self.holds(user, self.levels[issue["level"]], issue):
            return False
        shown_to = None if comment is None else self.comments[str(number)][comment]
        return shown_to is None or self.holds(user, [shown_to], issue)

    # ---- what the API answers

    def get(self, url, params=None, headers=None):
        assert url.startswith(f"{BASE}/rest/api/3/") and headers == {"Accept": "application/json"}
        path = url[len(f"{BASE}/rest/api/3") :]
        self.requests.append(path)
        if path in self.answers:
            return self.answers[path]
        first, *rest = path[1:].split("/")
        if first == "mypermissions":
            return Response({"permissions": {"ADMINISTER": {"key": "ADMINISTER", "havePermission": self.administers}}})
        if first == "applicationrole":
            groups = self.applications.get(rest[0])
            return (
                GONE if groups is None else Response({"key": rest[0], "groupDetails": [{"groupId": g} for g in groups]})
            )
        if first == "issuesecurityschemes":
            assert rest == ["level", "member"]
            return self.listed("values", self.members(), params, last=True)
        if first == "issue":
            number = self.number(rest[0])
            if number is None:
                return GONE
            if rest[1:] == ["comment"]:
                return self.listed("comments", self.shown(number), params)
            return Response(self.body(number, params["fields"].split(",")))
        assert first == "project"
        project = self.projects.get(rest[0])
        if project is None:
            return GONE
        if rest[1:] == ["permissionscheme"]:
            assert params == {"expand": "permissions"}
            grants = [{"id": 1, "permission": "ADMINISTER_PROJECTS", "holder": {"type": "user", "value": "boss"}}]
            grants += [{"id": 2, "permission": "BROWSE_PROJECTS", "holder": self.holder(*h)} for h in project["browse"]]
            return Response({"id": 10000, "name": "A scheme", "permissions": grants})
        if rest[1:] == ["issuesecuritylevelscheme"]:
            return Response({"id": 10010, "levels": []}) if project["secured"] else GONE
        if rest[1:] == ["role"]:
            return Response({name: f"{url}/{number}" for number, (name, *_) in project["roles"].items()})
        if rest[1:2] == ["role"]:
            if rest[2] not in project["roles"]:
                return GONE
            _, users, groups = project["roles"][rest[2]]
            actors = [{"type": "atlassian-user-role-actor", "actorUser": {"accountId": u}} for u in users]
            actors += [
                {"type": "atlassian-group-role-actor", "actorGroup": {"groupId": g, "name": "G"}} for g in groups
            ]
            return Response({"id": int(rest[2]), "name": project["roles"][rest[2]][0], "actors": actors})
        assert params == {"expand": "lead"}
        lead = {"accountId": project["lead"]}
        facts = {"style": project["style"], "archived": project["archived"]}
        return Response({"id": rest[0], "key": "EX", "lead": lead, **facts})

    def post(self, url, json=None, headers=None):
        assert url == f"{BASE}/rest/api/3/issue/bulkfetch" and headers == {"Accept": "application/json"}
        self.requests.append("/issue/bulkfetch")
        if "/issue/bulkfetch" in self.answers:
            return self.answers["/issue/bulkfetch"]
        assert len(json["issueIdsOrKeys"]) <= 100
        numbers = {n for name in json["issueIdsOrKeys"] if (n := self.number(name)) is not None}
        errors = [{"id": n, "errorMessage": "Try again"} for n in numbers if n in self.failing]
        found = [self.body(n, json["fields"]) for n in sorted(numbers - set(self.failing), key=int)]
        return Response({"issues": found, "issueErrors": errors})

    def number(self, name):
        for number, issue in self.issues.items():
            if name in (number, issue["key"], issue.get("old_key")) and not issue["hidden"]:
                return number
        return None

    def body(self, number, asked):
        issue = self.issues[number]
        level = issue["level"]
        fields = {
            "project": {"id": issue["project"], "key": "EX"},
            "security": None if level is None else {"id": level, "name": "A level"},
            "assignee": issue["assignee"] and {"accountId": issue["assignee"], "displayName": "A"},
            "reporter": issue["reporter"] and {"accountId": issue["reporter"], "displayName": "R"},
            PEOPLE_FIELD: issue["people"] and [{"accountId": u} for u in issue["people"]],
            GROUP_FIELD: issue["picked"] and [{"groupId": g, "name": "G"} for g in issue["picked"]],
        }
        return {"id": number, "key": issue["key"], "fields": {k: v for k, v in fields.items() if k in asked}}

    def holder(self, kind, name=None):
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
        named = {} if name is None else {"parameter": "its name" if kind == "group" else name, "value": name}
        return {"type": types.get(kind, kind), **named}

    def members(self):
        return [
            {"id": str(n), "issueSecurityLevelId": level, "holder": self.holder(*h)}
            for level, holders in self.levels.items()
            for n, h in enumerate(holders)
        ]

    def shown(self, number):
        found = []
        for comment_id, shown_to in self.comments.get(number, {}).items():
            comment = {"id": comment_id, "body": {}}
            if shown_to is not None:
                kind, name = shown_to
                roles = self.projects[self.issues[number]["project"]]["roles"]
                called = roles[name][0] if kind == "role" and name in roles else name
                comment["visibility"] = {
                    "type": kind,
                    "value": "a name" if kind == "group" else called,
                    "identifier": called,
                }
            found.append(comment)
        return found

    def listed(self, key, entries, params, last=False):
        if "levelId" in params:
            entries = [e for e in entries if e["issueSecurityLevelId"] == params["levelId"]]
        start = params["startAt"]
        end = start + min(self.page_size, params["maxResults"])
        body = {key: entries[start:end], "startAt": start, "maxResults": self.page_size, "total": len(entries)}
        return Response(body | {"isLast": end >= len(entries)} if last else body)


STAFF = Access(groups=["g-staff"])


def small_site(**kwargs):
    """A project for staff: issue 1 is open to them, and issue 2 has a level for HR and its reporter."""
    site = Site()
    site.project(**kwargs)
    site.levels["900"] = [("group", "g-hr"), ("reporter",)]
    site.issue(1)
    site.issue(2, level="900")
    return site


def levels(site, issue, **kwargs):
    return JiraACL(site, BASE, **kwargs).access(issue)


# ---- the rules, one by one -----------------------------------------------------------------------


def test_an_issue_is_read_by_whoever_may_browse_its_project():
    assert levels(small_site(), 1) == levels(small_site(), "EX-1") == (STAFF,)


def test_an_issue_with_a_security_level_needs_the_project_and_the_level():
    assert levels(small_site(), 2) == (STAFF, Access(["rae"], ["g-hr"]))


def test_a_level_without_members_lets_in_nobody():
    site = small_site()
    site.levels["901"] = []
    site.issue(3, level="901")
    assert levels(site, 3) == (STAFF, Access())
    site.answers["/issuesecurityschemes/level/member"] = GONE
    assert levels(site, 2) == (STAFF, Access())


def test_members_of_another_level_do_not_count():
    site = small_site()
    others = [{"id": "1", "issueSecurityLevelId": "999", "holder": {"type": "user", "value": "eve"}}]
    site.answers["/issuesecurityschemes/level/member"] = Response({"values": others, "total": 1, "isLast": True})
    assert levels(site, 2) == (STAFF, Access())


@pytest.mark.parametrize(
    ("holder", "access"),
    [
        (("user", "ann"), Access(["ann"])),
        (("group", "g-eng"), Access(groups=["g-eng"])),
        (("role", "10"), Access(["rob"], ["g-role"])),
        (("role", "99"), Access()),
        (("application", "jira-software"), Access(groups=["g-software"])),
        (("application", "jira-unknown"), Access()),
        (("logged-in",), Access(groups=[LOGGED_IN])),
        (("anyone",), Access(groups=[LOGGED_IN])),
        (("assignee",), Access(["ash"])),
        (("reporter",), Access(["rae"])),
        (("lead",), Access(["lea"])),
        (("people-field",), Access(["pat", "pia"])),
        (("group-field",), Access(groups=["g-picked"])),
        (("portal",), Access()),
        (("somebody-new", "ann"), Access()),
    ],
)
def test_each_kind_of_holder_in_the_project_and_in_a_level(holder, access):
    site = Site()
    site.project(browse=[holder], roles={"10": ("Developers", ["rob"], ["g-role"])})
    site.levels["900"] = [holder]
    site.issue(1, level="900", assignee="ash", people=["pat", "pia"], picked=["g-picked"])
    assert levels(site, 1) == (access, access)


def test_a_project_open_to_the_public_lets_everyone_in_only_when_you_say_so():
    site = Site()
    site.project(browse=[("anyone",)])
    site.issue(1)
    assert levels(site, 1) == (Access(groups=[LOGGED_IN]),)
    assert levels(site, 1, anonymous=True) == (Access(groups=[LOGGED_IN], everyone=True),)
    assert levels(site, 1, class_prefix="jira:") == (Access(groups=["jira:logged-in"]),)


def test_a_named_application_is_never_read_as_any_logged_in_user():
    for holder in ({"parameter": "jira-software"}, {"value": "jira-software"}):
        assert holder_access([{"type": "applicationRole", **holder}]) == Access()
    granted = {"jira-software": Access(groups=["g-software"])}
    assert holder_access([{"type": "applicationRole", "parameter": "jira-software"}], applications=granted) == (
        Access(groups=["g-software"])
    )


@pytest.mark.parametrize("value", [None, "", " ", True, ["ann"], {"accountId": "ann"}])
def test_a_holder_without_a_usable_name_grants_nothing(value):
    kinds = ("user", "group", "projectRole", "userCustomField", "groupCustomField")
    assert holder_access([{"type": kind, "value": value} for kind in kinds]) == Access()


def test_a_user_or_group_may_be_described_instead_of_named():
    holders = [
        {"type": "user", "expand": "user", "user": {"accountId": "ann", "displayName": "Ann"}},
        {"type": "group", "expand": "group", "group": {"groupId": "g-a", "name": "A"}},
    ]
    assert holder_access(holders) == Access(["ann"], ["g-a"])
    assert (
        holder_access([{"type": "user", "user": {"displayName": "Ann"}}, {"type": "group", "group": "A"}]) == Access()
    )


def test_field_values_of_other_shapes_grant_nothing():
    fields = {"a": "ann", "b": ["ann", None, {"name": "ann"}], "assignee": None}
    holders = [{"type": kind, "value": f} for kind in ("userCustomField", "groupCustomField") for f in "ab"]
    assert holder_access([*holders, {"type": "assignee"}, None, "x"], fields) == Access()


def test_the_lead_is_nobody_when_the_project_has_none():
    site = Site()
    site.project(browse=[("lead",)], lead=None)
    site.issue(1)
    assert levels(site, 1) == NOBODY


@pytest.mark.parametrize("facts", [{"style": "next-gen"}, {"style": None}, {"archived": True}])
def test_projects_this_module_does_not_read_are_readable_by_nobody(facts):
    assert levels(small_site(**facts), 1) == levels(small_site(**facts), 2) == NOBODY


def test_an_issue_that_is_gone_or_hidden_is_readable_by_nobody():
    site = small_site()
    site.issue(3, hidden=True)
    assert JiraACL(site, BASE).access_many([1, 3, "404", "EX-404"]) == {
        "1": (STAFF,),
        "3": NOBODY,
        "404": NOBODY,
        "EX-404": NOBODY,
    }


def test_issues_of_a_project_that_is_gone_are_readable_by_nobody():
    site = small_site()
    site.answers["/project/1"] = GONE
    assert levels(site, 1) == levels(site, 2) == NOBODY


def test_a_moved_issue_is_found_by_its_old_key():
    site = small_site()
    site.issue(3, key="NEW-7", old_key="OLD-3")
    assert levels(site, "OLD-3") == levels(site, "NEW-7") == (STAFF,)


def test_many_issues_take_one_request_for_each_hundred_and_read_each_rule_once():
    site = small_site()
    for number in range(3, 251):
        site.issue(number, level="900" if number % 2 else None)
    found = JiraACL(site, BASE).access_many(range(1, 251))
    assert len(found) == 250 and found["249"] == (STAFF, Access(["rae"], ["g-hr"])) and found["250"] == (STAFF,)
    assert site.requests.count("/issue/bulkfetch") == 3
    assert site.requests.count("/project/1/permissionscheme") == 1
    assert site.requests.count("/issuesecurityschemes/level/member") == 1


def test_a_field_named_by_a_rule_is_read_in_the_same_answer_as_the_rest():
    site = Site()
    site.project(browse=[("people-field",)])
    site.levels["900"] = [("group-field",)]
    site.issue(1, level="900", people=["pat"], picked=["g-picked"])
    assert levels(site, 1) == (Access(["pat"]), Access(groups=["g-picked"]))
    assert site.requests.count("/issue/bulkfetch") == 2


# ---- comments ------------------------------------------------------------------------------------


def test_a_comment_shown_to_a_group_or_role_is_one_level_more():
    site = small_site(roles={"10": ("Developers", ["rob"], ["g-role"])})
    site.comments["2"] = {"1": None, "2": ("group", "g-eng"), "3": ("role", "10"), "4": ("role", "99"), "5": ("x", "y")}
    issue = (STAFF, Access(["rae"], ["g-hr"]))
    assert JiraACL(site, BASE).comments("EX-2") == {
        "1": issue,
        "2": (*issue, Access(groups=["g-eng"])),
        "3": (*issue, Access(["rob"], ["g-role"])),
        "4": (*issue, Access()),
        "5": (*issue, Access()),
    }


def test_an_issue_that_is_gone_has_no_comments():
    site = small_site()
    assert JiraACL(site, BASE).comments(404) == JiraACL(site, BASE).comments(1) == {}
    site.answers["/issue/1/comment"] = GONE  # deleted between the two requests
    assert JiraACL(site, BASE).comments(1) == {}


def test_a_comment_for_a_role_that_cannot_be_found_is_shown_to_nobody():
    site = small_site(roles={"10": ("Developers", ["rob"], [])})
    site.comments["1"] = {"1": ("role", "10")}
    site.answers["/project/1/role"] = GONE
    assert JiraACL(site, BASE).comments(1) == {"1": (STAFF, Access())}


def test_a_comment_without_an_id_is_an_error():
    site = small_site()
    site.answers["/issue/1/comment"] = Response({"comments": [{"visibility": None}], "total": 1})
    with pytest.raises(ValueError, match="comment that has no id"):
        JiraACL(site, BASE).comments(1)


# ---- answers that must stop the sync -------------------------------------------------------------


def test_credentials_that_do_not_administer_jira_are_refused():
    site = small_site()
    site.administers = False
    with pytest.raises(ValueError, match="Administer Jira"):
        levels(site, 1)
    site.answers["/mypermissions"] = GONE
    with pytest.raises(ValueError, match="base_url"):
        levels(site, 1)


def test_an_issue_jira_cannot_read_now_is_an_error_and_not_a_deleted_one():
    site = small_site()
    site.failing = ["2"]
    with pytest.raises(ValueError, match="try again: 2"):
        JiraACL(site, BASE).access_many([1, 2])


def issue_answer(**fields):
    return Response({"issues": [{"id": "1", "key": "EX-1", "fields": fields}], "issueErrors": []})


def test_an_issue_that_does_not_say_whether_it_has_a_level_is_an_error():
    site = small_site()
    site.answers["/issue/bulkfetch"] = issue_answer(project={"id": "1"})
    with pytest.raises(ValueError, match="whether it has a security level"):
        levels(site, 1)
    site.projects["1"]["secured"] = False  # no level can exist, and Jira may then leave the field out
    assert levels(site, 1) == (STAFF,)


@pytest.mark.parametrize(
    ("path", "answer", "message"),
    [
        ("/issue/bulkfetch", issue_answer(security=None), "without the project"),
        ("/issue/bulkfetch", issue_answer(project={"id": "1"}, security={"name": "A level"}), "has no id"),
        ("/issue/bulkfetch", issue_answer(project={"id": "1"}, security="A level"), "has no id"),
        ("/issue/bulkfetch", Response({}), "without a list of issues"),
        ("/issue/bulkfetch", GONE, "HTTP 404"),
        ("/issue/bulkfetch", Response([]), "not a JSON object"),
        ("/issue/bulkfetch", Response({}, 202), "HTTP 202"),
        ("/project/1/permissionscheme", Response({"id": 1}), "without its permissions"),
        ("/issuesecurityschemes/level/member", Response({"total": 1}), "without a list of values"),
        ("/issuesecurityschemes/level/member", Response({"values": [], "total": 1}), "empty page"),
    ],
)
def test_an_answer_that_cannot_be_read_is_an_error(path, answer, message):
    site = small_site()
    site.answers[path] = answer
    with pytest.raises(ValueError, match=message):
        levels(site, 2 if "level" in path else 1)


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500, 503])
@pytest.mark.parametrize("path", ["/issue/bulkfetch", "/project/1", "/project/1/permissionscheme", "/mypermissions"])
def test_any_other_failure_is_raised(path, status):
    site = small_site()
    site.answers[path] = Response({}, status)
    with pytest.raises(HTTPError):
        levels(site, 1)


def test_arguments_that_cannot_be_right_are_refused():
    acl = JiraACL(small_site(), BASE + "/")
    assert acl.access_many([]) == {} and acl.base_url == BASE
    with pytest.raises(TypeError, match="collection"):
        acl.access_many("EX-1")
    for name in ("", "EX 1", "../project", "EX-1?x=1", "é-1"):
        with pytest.raises(ValueError, match="id or key"):
            acl.access(name)
    with pytest.raises(ValueError, match="base_url"):
        JiraACL(small_site(), "example.atlassian.net")
    with pytest.raises(ValueError, match="class_prefix"):
        JiraACL(small_site(), BASE, class_prefix="")


# ---- against the facts, at random ----------------------------------------------------------------

USERS = ["ann", "ben", "cy", "dee", "eli"]
GROUPS = ["g-a", "g-b", "g-software"]


def random_site(rng):
    def holders():
        kinds = [("user", rng.choice(USERS)), ("group", rng.choice(GROUPS)), ("role", rng.choice(["10", "11", "99"]))]
        kinds += [("application", "jira-software"), ("application", "gone"), ("logged-in",), ("anyone",), ("lead",)]
        kinds += [("assignee",), ("reporter",), ("people-field",), ("group-field",), ("portal",)]
        return rng.sample(kinds, rng.choice([0, 1, 1, 2, 3]))

    def some(names, most=2):
        return rng.sample(names, rng.randint(0, most))

    site = Site(page_size=rng.choice([1, 2, 50]))
    site.groups = {user: some(GROUPS, 3) for user in USERS}
    for number in (1, 2, 3):
        roles = {n: (f"Role {n}", some(USERS), some(GROUPS)) for n in ("10", "11")}
        style = "next-gen" if rng.random() < 0.1 else "classic"
        archived = rng.random() < 0.05
        site.project(number, holders(), rng.choice(USERS), roles, style=style, archived=archived)
    site.levels = {"900": holders(), "901": holders()}
    for number in range(1, 13):
        site.issue(
            number,
            rng.choice([1, 2, 3]),
            rng.choice([None, "900", "901"]),
            assignee=rng.choice([None, *USERS]),
            reporter=rng.choice([None, *USERS]),
            people=some(USERS),
            picked=some(GROUPS),
            hidden=rng.random() < 0.1,
        )
        shown = [None, ("group", rng.choice(GROUPS)), ("role", rng.choice(["10", "11", "99"]))]
        site.comments[str(number)] = {f"{number}0{n}": s for n, s in enumerate(shown)}
    return site


@settings(max_examples=150, deadline=None)
@given(st.integers(0, 2**32))
def test_searches_return_what_jira_lets_each_user_read(seed):
    """Through the metadata and the authorizer: every issue and comment, for every user, no more and no less."""
    site = random_site(random.Random(seed))  # noqa: S311
    jira, acl = JiraACL(site, BASE), AccessLevels(3)
    chunks, expected = [], {user: set() for user in USERS}
    for number, found in jira.access_many(site.issues).items():
        chunks.append(Document(number, "text", acl.with_access({}, found)))
        for user in USERS:
            if site.may_read(user, number):
                expected[user].add(number)
        for comment, allowed in jira.comments(number).items():
            chunks.append(Document(comment, "text", acl.with_access({}, allowed)))
            for user in USERS:
                if site.may_read(user, number, comment):
                    expected[user].add(comment)
    retriever = PermissionedRetriever(InMemoryBackend(chunks), acl.authorizer())
    for user in USERS:
        result = retriever.retrieve("text", Subject(user, {*site.groups[user], LOGGED_IN}), k=len(chunks))
        assert {hit.id for hit in result.hits} == expected[user]
