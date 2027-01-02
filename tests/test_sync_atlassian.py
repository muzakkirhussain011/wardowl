import random

import pytest

from wardowl import (
    AnyOf,
    AuthorizationError,
    Document,
    Hit,
    InMemoryBackend,
    MappedAuthorizer,
    MetadataACLAuthorizer,
    PermissionedRetriever,
    Subject,
)
from wardowl.sync import Access, AccessLevels
from wardowl.sync.atlassian import AtlassianPeople

BASE = "https://example.atlassian.net"
ANN = "712020:ann-1"
ORG = "2e9a1c5f-org"
SEARCH = f"https://api.atlassian.com/admin/v2/orgs/{ORG}/directories/-/users/search"


class Response:
    def __init__(self, body, status_code=200):
        self.body, self.status_code = body, status_code

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


class Site:
    """Jira and Confluence: their people, and the API's answers about them."""

    def __init__(self, page=2, jira=BASE, confluence=f"{BASE}/wiki"):
        self.page, self.jira, self.confluence = page, jira, confluence
        self.people = {}
        self.browses = True  # the credentials may browse users and groups
        self.exact = True  # the administration API gives the people asked for, and nobody else
        self.answers = {}  # the request's name -> what to answer or raise instead
        self.requests = []

    def person(self, account, email, name="Somebody", groups=(), **facts):
        kept = {"verified": True, "managed": False, "status": "active", "active": True, "type": "atlassian"}
        kept |= {"jira": True, "confluence": True, "guest": False}
        assert facts.keys() <= kept.keys()
        self.people[account] = kept | facts | {"email": email, "name": name, "groups": list(groups)}

    def get(self, url, params=None, headers=None):
        assert headers == {"Accept": "application/json"}
        name = url.removeprefix(f"{self.confluence}/rest/api/").removeprefix(f"{self.jira}/rest/api/3/")
        return self.answer(name, params)

    def answer(self, name, params):
        self.requests.append(name)
        instead = self.answers.get(name)
        if isinstance(instead, Exception):
            raise instead
        if instead is not None:
            return instead
        return getattr(self, "get_" + name.replace("/", "_"))(**params or {})

    def shown(self, account):
        who = self.people[account]
        # The address is hidden here, as Atlassian does it unless the person chose otherwise.
        kept = {"accountId": account, "displayName": who["name"], "active": who["active"], "accountType": who["type"]}
        return kept | {"emailAddress": None}

    def get_user_current(self):
        return Response({"type": "known", "accountId": next(iter(self.people)), "accountType": "atlassian"})

    def get_mypermissions(self, permissions):
        return Response({"permissions": {permissions: {"key": permissions, "havePermission": self.browses}}})

    def get_users_search(self, emails, limit, cursor="0"):
        wanted = [email.lower() for email in emails]
        found = [
            {
                "accountId": account,
                "accountType": who["type"],
                "status": who["status"] if who["active"] else "deactivated",
                "name": who["name"],
                "email": who["email"],
                "emailVerified": who["verified"],
                "claimStatus": "managed" if who["managed"] else "unmanaged",
            }
            for account, who in self.people.items()
            if not self.exact or who["email"].lower() in wanted
        ]
        start, end = int(cursor), int(cursor) + min(limit, self.page)
        links = {"self": cursor} | ({"next": str(end)} if end < len(found) else {})
        return Response({"data": found[start:end], "links": links})

    def get_user(self, accountId, expand):
        assert expand == "applicationRoles"
        if accountId not in self.people:
            return Response({"errorMessages": ["Specified user does not exist"]}, 404)
        roles = [{"key": "jira-software"}] if self.people[accountId]["jira"] else []
        return Response(self.shown(accountId) | {"applicationRoles": {"size": len(roles), "items": roles}})

    def get_user_groups(self, accountId):
        return Response([{"name": f"name of {g}", "groupId": g} for g in self.people[accountId]["groups"]])

    def get_search_user(self, cql, limit):
        account = cql.removeprefix('user.accountid = "').removesuffix('"')
        who = self.people.get(account)
        if who is None or not who["active"] or not who["confluence"] or who["guest"]:
            return Response({"results": []})
        user = {"accountId": account, "accountType": who["type"], "isGuest": False}
        return Response({"results": [{"user": user, "title": who["name"]}]})

    def get_user_memberof(self, accountId, start, limit):
        groups = [{"name": f"name of {g}", "id": g} for g in self.people[accountId]["groups"]]
        return Response({"results": groups[start : start + min(limit, self.page)]})


class Admin:
    """The organization's administration API, over the same people."""

    def __init__(self, site):
        self.site = site

    def post(self, url, json=None, headers=None):
        assert url == SEARCH and headers == {"Accept": "application/json"}
        return self.site.answer("users/search", json)


def people_of(site, **settings):
    return AtlassianPeople(site, BASE, Admin(site), ORG, **settings)


def site_with_ann(**facts):
    site = Site()
    site.person(ANN, "ann@example.com", "Ann", ["g-1", "g-2", "g-3"], **facts)
    return site


def both(site, email):
    people = people_of(site)
    account = people.account(email)
    return account, account and people.in_jira(account), account and people.in_confluence(account)


def test_a_person_is_found_by_their_address_with_every_group():
    account, jira, confluence = both(site_with_ann(), "ann@example.com")
    assert account == ANN
    assert jira == Subject(ANN, {"g-1", "g-2", "g-3", "class:logged-in"})
    assert confluence == Subject(ANN, {"g-1", "g-2", "g-3", "class:all-licensed-users"})


def test_the_address_may_be_written_in_other_case():
    site = site_with_ann()
    site.people[ANN]["email"] = "Ann@Example.com"
    assert both(site, "aNN@example.COM")[0] == ANN


@pytest.mark.parametrize(
    "facts",
    [
        {"verified": False},
        {"verified": None},
        {"verified": "true"},
        {"active": False},
        {"status": "suspended"},
        {"status": "not_invited"},
        {"status": None},
        {"managed": True, "status": "for_deletion"},
        {"type": "app"},
        {"type": "customer"},
        {"type": "unknown"},
    ],
)
def test_an_account_that_proves_nothing_is_not_found(facts):
    assert both(site_with_ann(**facts), "ann@example.com") == (None, None, None)


def test_an_address_of_the_companys_own_domain_needs_no_second_proof():
    assert both(site_with_ann(verified=False, managed=True), "ann@example.com")[0] == ANN


@pytest.mark.parametrize("page", [1, 2, 50])
def test_people_who_were_not_asked_for_are_passed_over(page):
    site = Site(page=page)
    site.exact = False  # as if the API's filter did not work
    for n in range(5):
        site.person(f"mallory-{n}", f"m{n}@example.com", "ann@example.com", ["g-hr"])
    assert both(site, "ann@example.com") == (None, None, None)
    site.person(ANN, "ann@example.com", "Ann")  # on the last page
    assert both(site, "ann@example.com")[0] == ANN


@pytest.mark.parametrize(
    ("asked", "shown"),
    [
        ("ann@example.com", "ann@example.com.evil.org"),
        ("ann@example.co", "ann@example.com"),
        ("strasse@example.com", "straße@example.com"),
        ("kim@example.com", "\u212aim@example.com"),
        ("ann@example.com", " ann@example.com"),
    ],
)
def test_another_address_is_another_person(asked, shown):
    site = Site()
    site.exact = False
    site.person(ANN, shown, asked)
    assert both(site, asked)[0] is None


@pytest.mark.parametrize("page", [1, 50])
def test_two_accounts_with_one_address_are_nobody(page):
    site = site_with_ann()
    site.page = page
    site.person("other", "ANN@example.com", "Ann")
    assert both(site, "ann@example.com") == (None, None, None)
    site.people["other"]["status"] = "suspended"  # one of them may not sign in, so the other is meant
    assert both(site, "ann@example.com")[0] == ANN


@pytest.mark.parametrize("email", ["", "ann", " ", None, 7, "ann @example.com", "ann@example.com\n"])
def test_what_is_no_address_asks_nothing(email):
    site = site_with_ann()
    assert people_of(site).account(email) is None and site.requests == []


@pytest.mark.parametrize("account", ["", None, 7, 'x" or user != "', "a b", "a/b", "é"])
def test_what_is_no_account_id_asks_nothing(account):
    site = site_with_ann()
    people = AtlassianPeople(site, BASE)
    assert people.in_jira(account) is None and people.in_confluence(account) is None and site.requests == []


def test_the_check_tries_both_credentials():
    site = site_with_ann()
    people_of(site).check()
    confluence = ["user/current", "search/user", *["user/memberof"] * 3]
    assert site.requests == ["users/search", *confluence, "mypermissions"]
    for products, asked in (("jira", ["mypermissions"]), (["confluence"], confluence)):
        site.requests.clear()
        people_of(site).check(products)
        assert site.requests == ["users/search", *asked]
    for wrong in ([], "", ["jira", "trello"]):
        with pytest.raises(ValueError, match="products are"):
            people_of(site).check(wrong)
    site.answers["users/search"] = Response({}, 401)
    with pytest.raises(AuthorizationError, match="users/search answered with HTTP 401, asked with the organization"):
        people_of(site).check()
    AtlassianPeople(site, BASE).check()  # without an organization only the site is asked
    site.browses = False
    with pytest.raises(AuthorizationError, match="lack Jira's global permission Browse users and groups"):
        AtlassianPeople(site, BASE).check()
    for odd in ({}, [], None, {"permissions": {"USER_PICKER": {}}}, {"permissions": {"USER_PICKER": True}}):
        site.answers["mypermissions"] = Response(odd)
        with pytest.raises(AuthorizationError, match="mypermissions answered in a form"):
            AtlassianPeople(site, BASE).check()


def test_the_check_needs_an_account_that_may_use_confluence():
    site = site_with_ann()
    site.people[next(iter(site.people))]["confluence"] = False
    with pytest.raises(AuthorizationError, match="own account has no licence for Confluence"):
        AtlassianPeople(site, BASE).check()
    AtlassianPeople(site, BASE).check("jira")
    for odd in ([], None, {"type": "anonymous"}):
        site.answers["user/current"] = Response(odd)
        with pytest.raises(AuthorizationError, match="user/current answered in a form"):
            AtlassianPeople(site, BASE).check("confluence")


@pytest.mark.parametrize(
    "told",
    [
        [{"isGuest": True}, {}],
        [{}, {"isExternalCollaborator": True}],
        [{"active": False}],
        [{"accountStatus": "inactive"}],
        [{}, {"accountType": "app"}],
    ],
)
def test_confluence_must_never_say_guest_or_inactive(told):
    site = site_with_ann()
    account = next(iter(site.people))
    plain = {"accountId": account, "accountType": "atlassian"}
    site.answers["search/user"] = Response({"results": [{"user": plain | more} for more in told]})
    assert AtlassianPeople(site, BASE).in_confluence(account) is None
    site.answers["search/user"] = Response({"results": [{"user": plain | {"active": True, "accountStatus": "active"}}]})
    assert AtlassianPeople(site, BASE).in_confluence(account) is not None


def test_a_list_without_an_end_is_an_error():
    site = site_with_ann()
    account, who = next(iter(site.people.items()))
    asked = []

    def endless(answer):
        asked.append(answer)
        if len(asked) > 1000:
            pytest.fail("was asked without an end")  # instead of a test that never ends either
        return Response(answer)

    site.get_user_memberof = lambda accountId, start, limit: endless({"results": [{"id": "g"}]})
    with pytest.raises(AuthorizationError, match="user/memberof did not come to an end"):
        AtlassianPeople(site, BASE).in_confluence(account)
    site.get_users_search = lambda **_: endless({"data": [], "links": {"next": f"c{len(asked)}"}})
    with pytest.raises(AuthorizationError, match="users/search did not come to an end"):
        people_of(site).account(who["email"])


def test_an_answer_from_another_address_counts_for_nothing():
    site = site_with_ann()
    account, who = next(iter(site.people.items()))
    for name, ask in (
        ("users/search", lambda: people_of(site).account(who["email"])),
        ("user", lambda: people_of(site).in_jira(account)),
    ):
        moved = Response({"data": [], "links": {}})
        moved.history = [Response({}, 307)]  # as requests leaves it after following a redirect
        site.answers[name] = moved
        with pytest.raises(AuthorizationError, match="sent the request on to another address"):
            ask()


def test_without_an_organization_an_address_is_an_error_and_an_account_is_enough():
    people = AtlassianPeople(site_with_ann(), BASE)
    with pytest.raises(AuthorizationError, match="no administration API was given"):
        people.account("ann@example.com")
    assert people.in_jira(ANN) is not None and people.in_confluence(ANN) is not None


def test_each_product_answers_for_itself():
    assert both(site_with_ann(jira=False), "ann@example.com")[1] is None
    assert both(site_with_ann(jira=False), "ann@example.com")[2] is not None
    assert both(site_with_ann(confluence=False), "ann@example.com")[1] is not None
    assert both(site_with_ann(confluence=False), "ann@example.com")[2] is None
    assert both(site_with_ann(guest=True), "ann@example.com")[2] is None


def test_an_account_given_directly_must_still_be_an_active_person():
    for facts in ({"active": False}, {"type": "app"}):
        people = AtlassianPeople(site_with_ann(**facts), BASE)
        assert people.in_jira(ANN) is None and people.in_confluence(ANN) is None
    people = AtlassianPeople(Site(), BASE)  # HTTP 404 and an empty list
    assert people.in_jira(ANN) is None and people.in_confluence(ANN) is None


@pytest.mark.parametrize("flag", ["isGuest", "isExternalCollaborator", "externalCollaborator"])
def test_a_guest_in_the_answer_is_not_licensed(flag):
    site = site_with_ann()
    user = {"accountId": ANN, "accountType": "atlassian", flag: True}
    site.answers["search/user"] = Response({"results": [{"user": user}]})
    assert AtlassianPeople(site, BASE).in_confluence(ANN) is None


def test_an_answer_about_somebody_else_is_not_used():
    site = site_with_ann()
    other = {"accountId": "other", "accountType": "atlassian", "active": True}
    site.answers["search/user"] = Response({"results": [{"user": other}]})
    assert AtlassianPeople(site, BASE).in_confluence(ANN) is None
    site.answers["user"] = Response(other | {"applicationRoles": {"items": [{"key": "jira-software"}]}})
    with pytest.raises(AuthorizationError, match="a form this version does not know"):
        AtlassianPeople(site, BASE).in_jira(ANN)


@pytest.mark.parametrize("roles", [{}, {"applicationRoles": None}, {"applicationRoles": {"size": 1}}])
def test_an_answer_that_does_not_say_who_may_use_jira_is_an_error(roles):
    site = site_with_ann()
    site.answers["user"] = Response({"accountId": ANN, "accountType": "atlassian", "active": True} | roles)
    with pytest.raises(AuthorizationError, match="a form this version does not know"):
        AtlassianPeople(site, BASE).in_jira(ANN)


def test_a_group_without_an_id_gives_nothing():
    site = site_with_ann()
    site.answers["user/groups"] = Response([{"name": "g-hr", "groupId": None}, {"name": "x", "groupId": " "}])
    assert AtlassianPeople(site, BASE).in_jira(ANN).groups == {"class:logged-in"}


NAMES = ("users/search", "user", "user/groups", "search/user", "user/memberof")
ADDRESS = "GET https://example.atlassian.net/rest/api/3/user?accountId=712020:ann-1 for ann@example.com"
FAILURES = {
    "timeout": TimeoutError(ADDRESS),
    "no JSON": Response(ValueError(ADDRESS)),
    "rate limit": Response({}, 429),
    "lost credentials": Response([], 401),
    "forbidden": Response([], 403),
    "server error": Response([], 503),
    "no content": Response([], 204),
    "text": Response("ann@example.com"),
    "null": Response(None),
    "list of text": Response(["ann@example.com"]),
    "results of text": Response({"results": ["ann@example.com"]}),
    "results missing": Response({"size": 0}),
    "no account": Response({"results": [{"user": {}}]}),
    "no user": Response({"results": [{"title": "ann@example.com"}]}),
    "data of text": Response({"data": ["ann@example.com"], "links": {}}),
    "links of text": Response({"data": [], "links": "ann@example.com"}),
    "next is a number": Response({"data": [], "links": {"next": 7}}),
    "next never ends": Response({"data": [], "links": {"next": "ann@example.com"}}),
}


@pytest.mark.parametrize("kind", FAILURES)
@pytest.mark.parametrize("name", NAMES)
def test_every_failure_is_an_error_that_names_nobody(name, kind, caplog):
    site = site_with_ann()
    site.answers[name] = FAILURES[kind]
    people = people_of(site)
    ask = {"users/search": lambda: people.account("ann@example.com"), "user": lambda: people.in_jira(ANN)}
    ask |= {"user/groups": ask["user"]}
    ask |= dict.fromkeys(("search/user", "user/memberof"), lambda: people.in_confluence(ANN))
    if (name, kind) in {("user/memberof", "no account"), ("user/memberof", "no user")}:
        site.answers[name] = None  # a group without an id, which is allowed
        return
    with pytest.raises(AuthorizationError) as raised:
        ask[name]()
    told = f"{raised.value} {raised.value.__cause__} {caplog.text}"
    assert name in told and "ann" not in told.lower().replace("answered", "")
    assert raised.value.__cause__ is None and (raised.value.__suppress_context__ or raised.value.__context__ is None)
    site.answers.clear()
    assert ask[name]() is not None, "an error was remembered"


def test_an_account_that_matches_without_an_id_is_an_error():
    site = site_with_ann()
    user = {"email": "ann@example.com", "emailVerified": True, "status": "active", "accountType": "atlassian"}
    for odd in ({}, {"accountId": None}, {"accountId": 'x" or user != "'}):
        site.answers["users/search"] = Response({"data": [user | odd]})
        with pytest.raises(AuthorizationError, match="users/search answered in a form"):
            people_of(site).account("ann@example.com")


def test_a_later_page_of_the_address_search_that_fails_is_an_error():
    site = site_with_ann()
    site.page = 1
    site.person("other", "ann@example.com", "Ann")
    full = site.get_users_search(["ann@example.com"], 50)
    site.answers["users/search"] = full  # the first account, and a second page that answers with the first again
    with pytest.raises(AuthorizationError, match="users/search answered in a form"):
        people_of(site).account("ann@example.com")


def test_a_page_that_is_missing_anywhere_is_an_error():
    site = Site(page=1)
    site.person(ANN, "ann@example.com", "Ann", [f"g-{n}" for n in range(6)])
    for stop in range(1, 8):  # the licence, then six pages and the empty one
        calls = []

        class Failing:
            def get(self, url, calls=calls, stop=stop, **kwargs):
                calls.append(url)
                return Response({}, 500) if len(calls) > stop else site.get(url, **kwargs)

        with pytest.raises(AuthorizationError):
            AtlassianPeople(Failing(), BASE).in_confluence(ANN)


def test_a_missing_address_of_the_site_is_an_error_and_not_nobody():
    site = site_with_ann()
    site.answers = dict.fromkeys(NAMES, Response({}, 404))
    people = people_of(site)
    with pytest.raises(AuthorizationError, match="HTTP 404"):
        people.account("ann@example.com")
    with pytest.raises(AuthorizationError, match="HTTP 404"):
        people.in_confluence(ANN)


def test_answers_are_kept_for_max_age_and_no_longer(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("wardowl.sync.atlassian.time.monotonic", lambda: now[0])
    site = site_with_ann()
    people = people_of(site, max_age=60)
    assert people.in_jira(ANN).groups >= {"g-1"} and people.account("ann@example.com") == ANN
    asked = len(site.requests)
    site.people[ANN]["groups"] = ["g-9"]
    site.people[ANN]["status"] = "suspended"
    now[0] += 59.9
    assert people.in_jira(ANN).groups >= {"g-1"} and people.account("ANN@example.com") == ANN
    assert len(site.requests) == asked
    now[0] += 0.1
    assert people.in_jira(ANN).groups == {"g-9", "class:logged-in"} and people.account("ann@example.com") is None


def test_the_age_counts_from_before_the_first_request(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("wardowl.sync.atlassian.time.monotonic", lambda: now[0])
    site = site_with_ann()

    class Slow:
        def get(self, url, **kwargs):
            now[0] += 20
            return site.get(url, **kwargs)

    people = AtlassianPeople(Slow(), BASE, max_age=60)
    people.in_jira(ANN)  # read at 1000 and answered at 1040
    now[0] = 1060
    asked = len(site.requests)
    people.in_jira(ANN)
    assert len(site.requests) > asked


def test_nothing_is_kept_with_max_age_0_and_the_memory_has_an_end(monkeypatch):
    site = site_with_ann()
    people = AtlassianPeople(site, BASE, max_age=0)
    assert people.in_jira(ANN) == people.in_jira(ANN) and site.requests.count("user") == 2
    monkeypatch.setattr("wardowl.sync.atlassian._REMEMBERED", 3)
    people = people_of(site)
    for n in range(10):
        people.account(f"p{n}@example.com")
    assert list(people._kept["account"]) == [f"p{n}@example.com" for n in (7, 8, 9)]


def test_one_question_is_never_answered_with_another_ones_answer():
    site = site_with_ann(jira=False)
    people = AtlassianPeople(site, BASE)
    assert people.in_jira(ANN) is None and people.in_confluence(ANN) is not None and people.in_jira(ANN) is None


def test_oauth_uses_an_address_for_each_product():
    jira, confluence = "https://api.atlassian.com/ex/jira/c-1", "https://api.atlassian.com/ex/confluence/c-1/wiki"
    site = Site(jira=jira, confluence=confluence)
    site.person(ANN, "ann@example.com", "Ann", ["g-1"])
    people = AtlassianPeople(site, jira + "/", Admin(site), ORG, confluence_url=confluence + "/", class_prefix="class/")
    assert people.account("ann@example.com") == ANN
    assert people.in_jira(ANN).groups == {"g-1", "class/logged-in"}
    assert people.in_confluence(ANN).groups == {"g-1", "class/all-licensed-users"}


@pytest.mark.parametrize(
    "arguments",
    [
        {"base_url": "example.atlassian.net"},
        {"confluence_url": "example.atlassian.net/wiki"},
        {"class_prefix": ""},
        {"organization_id": ORG},
        {"admin_client": Site()},
        {"admin_client": Site(), "organization_id": ""},
        {"admin_client": Site(), "organization_id": "org/users"},
        {"max_age": -1},
        {"max_age": float("inf")},
        {"max_age": float("nan")},
        {"max_age": True},
        {"max_age": "60"},
    ],
)
def test_settings_that_make_no_sense_are_refused(arguments):
    with pytest.raises(ValueError):
        AtlassianPeople(Site(), **({"base_url": BASE} | arguments))


# ---- searching under the account that was found ---------------------------------------------------------


def reader(people, product):
    def found(subject):
        account = people.account(subject.attributes["email"])
        return None if account is None else getattr(people, product)(account)

    return found


@pytest.mark.parametrize("seed", range(20))
def test_searches_agree_with_a_model_of_the_site(seed):
    """Random sites with shared and unverified addresses, guests and apps: a reader gets what the model allows, no
    more, also when the administration API answers with people who were not asked for."""
    rng = random.Random(seed)  # noqa: S311
    site, groups = Site(page=rng.choice([1, 2, 7, 50])), [f"g-{n}" for n in range(6)]
    emails = [f"p{n}@example.com" for n in range(12)]
    site.exact = rng.random() < 0.5
    for n, email in enumerate(emails):
        facts = {k: rng.random() < 0.15 for k in ("unverified", "guest", "managed", "suspended")} | {
            "type": rng.choice(["atlassian"] * 8 + ["app"])
        }
        facts |= {k: rng.random() < 0.85 for k in ("active", "jira", "confluence")}
        facts |= {
            "verified": not facts.pop("unverified"),
            "status": "suspended" if facts.pop("suspended") else "active",
        }
        # Names that imitate another person's address, and now and then an address that two accounts show.
        shown = rng.choice(emails) if rng.random() < 0.1 else email
        name = rng.choice([*emails, "Somebody"])
        site.person(f"id-{n}", shown, name, rng.sample(groups, rng.randint(0, 3)), **facts)
    acl, company = AccessLevels(3), MetadataACLAuthorizer()
    names = [f"id-{n}" for n in range(12)]

    def rule(product):
        everybody = "class:logged-in" if product == "jira" else "class:all-licensed-users"
        return Access(rng.sample(names, rng.randint(0, 3)), rng.sample([*groups, everybody], rng.randint(0, 2)))

    for product in ("jira", "confluence"):
        levels = {f"c{n}": [rule(product) for _ in range(rng.randint(1, 3))] for n in range(40)}
        levels = {c: rules for c, rules in levels.items() if acl.fits(rules)}
        documents = [Document(c, "page", acl.with_access({}, rules)) for c, rules in levels.items()]
        documents += [Document(f"own-{u}", "page", {"allowed_users": [f"sub-{u}"]}) for u in range(12)]
        documents += [Document("trap", "page", {"allowed_users": names, "allowed_groups": groups})]
        people = people_of(site)
        mapped = MappedAuthorizer(reader(people, f"in_{product}"), acl.authorizer(), max_staleness=people.max_age)
        retriever = PermissionedRetriever(InMemoryBackend(documents), AnyOf(company, mapped))
        for n, email in enumerate(emails):
            asker = Subject(f"sub-{n}", ["staff"], {"email": email})
            owners = [
                a
                for a, w in site.people.items()
                if w["email"] == email and w["active"] and w["type"] == "atlassian"
                if w["status"] == "active" and (w["verified"] or w["managed"])
            ]
            allowed = {f"own-{n}"}
            if len(owners) == 1:
                who = site.people[owners[0]]
                if who[product] and not (product == "confluence" and who["guest"]):
                    has = {*who["groups"], "class:logged-in" if product == "jira" else "class:all-licensed-users"}
                    allowed |= {
                        c
                        for c, rules in levels.items()
                        if all(owners[0] in r.users or has & set(r.groups) for r in rules)
                    }
            assert {hit.id for hit in retriever.retrieve("page", asker, k=100).hits} == allowed


CHUNK = Hit("c", "", 1.0, AccessLevels(1).with_access({}, [Access([ANN])]))


def test_the_second_identity_is_all_the_inner_authorizer_sees():
    inner = MetadataACLAuthorizer()
    mapped = MappedAuthorizer(lambda s: Subject("account"), inner, max_staleness=0)
    asker = Subject("sub", ["hr"])
    hits = [Hit(n, "", 1.0, m) for n, m in (("1", {"allowed_users": ["account"]}), ("2", {"allowed_users": ["sub"]}))]
    hits += [Hit("3", "", 1.0, {"allowed_groups": ["hr"]})]
    assert mapped.check(asker, hits) == [True, False, False]
    assert mapped.filter_for(asker) == inner.filter_for(Subject("account")) == mapped.scope_for(asker)


def test_an_unknown_reader_reads_nothing_not_even_what_everyone_may():
    mapped = MappedAuthorizer(lambda s: None, MetadataACLAuthorizer(), max_staleness=0)
    hit = Hit("1", "", 1.0, {"allowed_users": ["sub"], "allowed_groups": ["*"]})
    assert mapped.check(Subject("sub"), [hit, hit]) == [False, False]
    backend = InMemoryBackend([Document("1", "page", dict(hit.metadata))])
    assert PermissionedRetriever(backend, mapped).retrieve("page", Subject("sub")).hits == []
    assert backend.search("page", 5, mapped.filter_for(Subject("sub"))) == []
    assert backend.search("page", 5, mapped.scope_for(Subject("sub"))) == []


@pytest.mark.parametrize("wrong", [lambda s: "ann", lambda s: 1 / 0, lambda s: s.attributes["email"], lambda s: False])
def test_a_lookup_that_goes_wrong_ends_the_search(wrong):
    mapped = MappedAuthorizer(wrong, MetadataACLAuthorizer(), max_staleness=0)
    for ask in (mapped.filter_for, mapped.scope_for, lambda s: mapped.check(s, [CHUNK])):
        with pytest.raises(AuthorizationError):
            ask(Subject("sub"))
    with pytest.raises(AuthorizationError):
        PermissionedRetriever(InMemoryBackend([]), AnyOf(MetadataACLAuthorizer(), mapped)).retrieve("q", Subject("s"))


def test_an_inner_authorizer_without_a_filter_has_none_here_either():
    class Checks:
        max_staleness = 5

        def check(self, subject, hits, action="read"):
            return [subject.id == "account"] * len(hits)

        def filter_for(self, subject, action="read"):
            return None

    mapped = MappedAuthorizer(lambda s: Subject("account"), Checks(), max_staleness=60)
    assert mapped.filter_for(Subject("sub")) is None and mapped.scope_for(Subject("sub")) is None
    assert mapped.check(Subject("sub"), [CHUNK]) == [True] and mapped.max_staleness == 65


def test_mapped_authorizer_refuses_settings_that_make_no_sense():
    with pytest.raises(TypeError, match="subject_for"):
        MappedAuthorizer(Subject("account"), MetadataACLAuthorizer(), max_staleness=0)
    with pytest.raises(ValueError, match="staleness"):
        MappedAuthorizer(lambda s: s, MetadataACLAuthorizer(), max_staleness=-1)
