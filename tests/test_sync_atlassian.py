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
        self.answers = {}  # the request's name -> what to answer or raise instead
        self.requests = []

    def person(self, account, email, name="Somebody", groups=(), **facts):
        kept = {"hidden": False, "active": True, "type": "atlassian", "jira": True, "confluence": True, "guest": False}
        assert facts.keys() <= kept.keys()
        self.people[account] = kept | facts | {"email": email, "name": name, "groups": list(groups)}

    def get(self, url, params=None, headers=None):
        assert headers == {"Accept": "application/json"}
        name = url.removeprefix(f"{self.confluence}/rest/api/").removeprefix(f"{self.jira}/rest/api/3/")
        self.requests.append(name)
        instead = self.answers.get(name)
        if isinstance(instead, Exception):
            raise instead
        if instead is not None:
            return instead
        return getattr(self, "get_" + name.replace("/", "_"))(**params)

    def shown(self, account):
        who = self.people[account]
        email = None if who["hidden"] else who["email"]
        kept = {"accountId": account, "displayName": who["name"], "active": who["active"], "accountType": who["type"]}
        return kept | {"emailAddress": email}

    def get_user_search(self, query, startAt, maxResults):
        if not self.browses:
            return Response([])
        # As Atlassian documents it: active users whose name or address begins with the text, hidden or not.
        found = [
            self.shown(account)
            for account, who in self.people.items()
            if who["active"] and any(v.lower().startswith(query.lower()) for v in (who["name"], who["email"]))
        ]
        return Response(found[startAt : startAt + min(maxResults, self.page)])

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


def site_with_ann(**facts):
    site = Site()
    site.person(ANN, "ann@example.com", "Ann", ["g-1", "g-2", "g-3"], **facts)
    return site


def both(site, email):
    people = AtlassianPeople(site, BASE)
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
        {"hidden": True},
        {"active": False},
        {"type": "app"},
        {"type": "customer"},
        {"type": "unknown"},
    ],
)
def test_an_account_that_proves_nothing_is_not_found(facts):
    assert both(site_with_ann(**facts), "ann@example.com") == (None, None, None)


def test_a_display_name_is_no_proof():
    site = Site()
    site.person("mallory", "mallory@example.com", "ann@example.com", ["g-hr"])
    assert both(site, "ann@example.com") == (None, None, None)
    site.person(ANN, "ann@example.com", "Ann")
    assert both(site, "ann@example.com")[0] == ANN  # on the second place of the first page
    for n in range(5):
        site.person(f"mallory-{n}", f"m{n}@example.com", "ann@example.com", ["g-hr"])
    site.people[ANN] = site.people.pop(ANN)  # now on a later page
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
    site.person(ANN, shown, asked)
    assert both(site, asked)[0] is None


def test_two_accounts_with_one_address_are_nobody():
    site = site_with_ann()
    site.person("other", "ANN@example.com", "Ann")
    assert both(site, "ann@example.com") == (None, None, None)


@pytest.mark.parametrize("email", ["", "ann", " ", None, 7, "ann @example.com", "ann@example.com\n"])
def test_what_is_no_address_asks_nothing(email):
    site = site_with_ann()
    assert AtlassianPeople(site, BASE).account(email) is None and site.requests == []


@pytest.mark.parametrize("account", ["", None, 7, 'x" or user != "', "a b", "a/b", "é"])
def test_what_is_no_account_id_asks_nothing(account):
    site = site_with_ann()
    people = AtlassianPeople(site, BASE)
    assert people.in_jira(account) is None and people.in_confluence(account) is None and site.requests == []


def test_credentials_that_may_not_browse_users_find_nobody():
    site = site_with_ann()
    site.browses = False
    assert both(site, "ann@example.com")[0] is None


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


NAMES = ("user/search", "user", "user/groups", "search/user", "user/memberof")
ADDRESS = "GET https://example.atlassian.net/rest/api/3/user/search?query=ann%40example.com"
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
}


@pytest.mark.parametrize("kind", FAILURES)
@pytest.mark.parametrize("name", NAMES)
def test_every_failure_is_an_error_that_names_nobody(name, kind, caplog):
    site = site_with_ann()
    site.answers[name] = FAILURES[kind]
    people = AtlassianPeople(site, BASE)
    ask = {"user/search": lambda: people.account("ann@example.com"), "user": lambda: people.in_jira(ANN)}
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
    people = AtlassianPeople(site, BASE)
    with pytest.raises(AuthorizationError, match="HTTP 404"):
        people.account("ann@example.com")
    with pytest.raises(AuthorizationError, match="HTTP 404"):
        people.in_confluence(ANN)


def test_too_many_people_with_one_name_are_an_error():
    site = Site(page=50)
    for n in range(1001):
        site.person(f"m-{n}", f"m{n}@example.com", "ann@example.com")
    with pytest.raises(AuthorizationError, match="too many people"):
        AtlassianPeople(site, BASE).account("ann@example.com")


def test_answers_are_kept_for_max_age_and_no_longer(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("wardowl.sync.atlassian.time.monotonic", lambda: now[0])
    site = site_with_ann()
    people = AtlassianPeople(site, BASE, max_age=60)
    assert people.in_jira(ANN).groups >= {"g-1"} and people.account("ann@example.com") == ANN
    asked = len(site.requests)
    site.people[ANN]["groups"] = ["g-9"]
    site.people[ANN]["hidden"] = True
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
    people = AtlassianPeople(site, BASE)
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
    people = AtlassianPeople(site, jira + "/", confluence_url=confluence + "/", class_prefix="class/")
    assert people.account("ann@example.com") == ANN
    assert people.in_jira(ANN).groups == {"g-1", "class/logged-in"}
    assert people.in_confluence(ANN).groups == {"g-1", "class/all-licensed-users"}


@pytest.mark.parametrize(
    "arguments",
    [
        {"base_url": "example.atlassian.net"},
        {"confluence_url": "example.atlassian.net/wiki"},
        {"class_prefix": ""},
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
    """Random sites with imitators, hidden addresses, guests and apps: a reader gets what the model allows, no more."""
    rng = random.Random(seed)  # noqa: S311
    site, groups = Site(page=rng.choice([1, 2, 7, 50])), [f"g-{n}" for n in range(6)]
    emails = [f"p{n}@example.com" for n in range(12)]
    for n, email in enumerate(emails):
        facts = {k: rng.random() < 0.15 for k in ("hidden", "guest")} | {
            "type": rng.choice(["atlassian"] * 8 + ["app"])
        }
        facts |= {k: rng.random() < 0.85 for k in ("active", "jira", "confluence")}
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
        people = AtlassianPeople(site, BASE)
        mapped = MappedAuthorizer(reader(people, f"in_{product}"), acl.authorizer(), max_staleness=people.max_age)
        retriever = PermissionedRetriever(InMemoryBackend(documents), AnyOf(company, mapped))
        for n, email in enumerate(emails):
            asker = Subject(f"sub-{n}", ["staff"], {"email": email})
            owners = [
                a
                for a, w in site.people.items()
                if w["email"] == email and w["active"] and w["type"] == "atlassian" and not w["hidden"]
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
    mapped = MappedAuthorizer(lambda s: Subject("account"), inner)
    asker = Subject("sub", ["hr"])
    hits = [Hit(n, "", 1.0, m) for n, m in (("1", {"allowed_users": ["account"]}), ("2", {"allowed_users": ["sub"]}))]
    hits += [Hit("3", "", 1.0, {"allowed_groups": ["hr"]})]
    assert mapped.check(asker, hits) == [True, False, False]
    assert mapped.filter_for(asker) == inner.filter_for(Subject("account")) == mapped.scope_for(asker)


def test_an_unknown_reader_reads_nothing_not_even_what_everyone_may():
    mapped = MappedAuthorizer(lambda s: None, MetadataACLAuthorizer())
    hit = Hit("1", "", 1.0, {"allowed_users": ["sub"], "allowed_groups": ["*"]})
    assert mapped.check(Subject("sub"), [hit, hit]) == [False, False]
    backend = InMemoryBackend([Document("1", "page", dict(hit.metadata))])
    assert PermissionedRetriever(backend, mapped).retrieve("page", Subject("sub")).hits == []
    assert backend.search("page", 5, mapped.filter_for(Subject("sub"))) == []
    assert backend.search("page", 5, mapped.scope_for(Subject("sub"))) == []


@pytest.mark.parametrize("wrong", [lambda s: "ann", lambda s: 1 / 0, lambda s: s.attributes["email"], lambda s: False])
def test_a_lookup_that_goes_wrong_ends_the_search(wrong):
    mapped = MappedAuthorizer(wrong, MetadataACLAuthorizer())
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
        MappedAuthorizer(Subject("account"), MetadataACLAuthorizer())
    with pytest.raises(ValueError, match="staleness"):
        MappedAuthorizer(lambda s: s, MetadataACLAuthorizer(), max_staleness=-1)
