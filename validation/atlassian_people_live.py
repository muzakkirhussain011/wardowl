"""Does AtlassianPeople find the right account on a live site, and do searches under it agree with the site?

    python atlassian_people_live.py --out results/atlassian-people/live.json

It needs the test site of `confluence_live.py` and `jira_live.py` (two people, an administrator's API
token) and an API key of its Atlassian organization. WARDOWL_ATLASSIAN_URL (without /wiki), _EMAIL,
_TOKEN, _ORGANIZATION and _ORGANIZATION_KEY hold them.

First it looks up both people by address, and addresses that belong to nobody. Then it takes the second
person's access to each product away and gives it back. Last it runs the two comparisons of the syncs
again, unchanged except that every reader's groups come from `AtlassianPeople`, which is given nothing but
the reader's address. It prints no address, name or account id.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Callable
from functools import partial
from typing import Any

import confluence_live
import httpx
import jira_live

from wardowl import Subject
from wardowl.sync.atlassian import AtlassianPeople

ADMIN = "https://api.atlassian.com/admin/v2/orgs"
SHOWN = ("accountType", "status", "accountStatus", "membershipStatus", "emailVerified", "claimStatus")


class Lookup:
    """Two people, known by account id only to this test, and by address only to AtlassianPeople."""

    searched: Callable[..., dict[tuple[str, str], bool]] | None = None  # set by `sync_live.py`

    def __init__(self, url: str, site: httpx.Client, admin: httpx.Client, organization: str) -> None:
        self.url, self.site, self.admin, self.organization = url, site, admin, organization
        self.confluence = confluence_live.Site(f"{url}/wiki", site)
        self.jira = jira_live.Site(url, site)
        self.report: dict[str, Any] = {"lookups": 0, "differences": []}

    def people(self, max_age: float = 0) -> AtlassianPeople:
        return AtlassianPeople(self.site, self.url, self.admin, self.organization, max_age=max_age)

    def expect(self, what: str, ours: Any, theirs: Any) -> None:
        self.report["lookups"] += 1
        if ours != theirs:
            self.report["differences"].append(what)
            print("DIFFERENT:", what, flush=True)

    def addresses(self, accounts: list[str]) -> dict[str, str]:
        """Each account's address, asked by account id: the other way round from AtlassianPeople."""
        url = f"{ADMIN}/{self.organization}/directories/-/users/search"
        answer = self.admin.post(url, json={"accountIds": accounts})
        if answer.status_code != 200:
            raise RuntimeError(f"the organization's API answered HTTP {answer.status_code}: {answer.text[:300]}")
        body = answer.json()
        found = {u["accountId"]: u for u in body["data"]}
        for n, account in enumerate(accounts):
            print("person", n, {k: found[account].get(k, "MISSING") for k in SHOWN}, flush=True)
        print("the answer's links", {k: type(v).__name__ for k, v in (body.get("links") or {}).items()})
        return {account: found[account]["email"] for account in accounts}

    def find(self, emails: dict[str, str]) -> None:
        people = self.people()
        for n, (account, email) in enumerate(emails.items()):
            name, domain = email.split("@")
            for written in (email, email.upper(), email.title()):
                self.expect(f"person {n} by address", people.account(written), account)
            nobody = [f"x{email}", f"{email}.example.org", f"{name}+wardowl-nobody@{domain}", f"{name}@example.org"]
            nobody += [name, domain, f"{name[:3]}*@{domain}", email[:-1]]
            for other in nobody:
                self.expect(f"an address like person {n}'s", people.account(other), None)
            self.expect(f"person {n} in Jira", people.in_jira(account), self.expected(account, "jira"))
            self.expect(
                f"person {n} in Confluence", people.in_confluence(account), self.expected(account, "confluence")
            )

    def gives_jira(self, details: str = "groupDetails") -> list[str]:
        """The groups whose members may use Jira, or those that new people join ("defaultGroupsDetails")."""
        return [g["groupId"] for role in self.jira.call("GET", "/applicationrole") for g in role[details]]

    def expected(self, account: str, product: str) -> Subject | None:
        if product == "jira":
            groups = self.jira.groups_of(account)
            return Subject(account, {*groups, "class:logged-in"}) if groups & {*self.gives_jira()} else None
        return Subject(account, {*self.confluence.groups_of(account), "class:all-licensed-users"})

    def take_away(self, account: str, product: str, seconds: float) -> None:
        """Access to a product comes from groups. Leave them all, wait, and join them again.

        Someone without access to Jira gets it first, and loses it again at the end.
        """
        member = self.people().in_jira if product == "jira" else self.people().in_confluence
        groups = self.jira.groups_of(account)
        if product == "jira":
            giving = {*self.gives_jira()}
        else:
            named = self.jira.call("GET", "/user/groups", params={"accountId": account})
            giving = {g["groupId"] for g in named if g["name"].startswith("confluence-")}
        left = sorted(groups & giving)
        print(product, "access comes from", len(left), "groups", flush=True)
        lent = self.gives_jira("defaultGroupsDetails")[:1] if product == "jira" and not left else []
        try:
            for group in lent:
                self.jira.member(group, account, True)
                self.report["jira lent after"] = self.wait(lambda: member(account) is not None, seconds)
                self.expect("jira lent", member(account), self.expected(account, product))
            try:
                for group in left or lent:
                    self.jira.member(group, account, False)
                self.report[f"{product} taken away after"] = self.wait(lambda: member(account) is None, seconds)
            finally:
                for group in left or lent:
                    self.jira.member(group, account, True)
            self.report[f"{product} given back after"] = self.wait(lambda: member(account) is not None, seconds)
        finally:
            for group in lent:
                self.jira.member(group, account, False)
        for way in ("taken away", "given back"):
            self.expect(f"{product} {way}", self.report[f"{product} {way} after"] is not None, True)
        print(product, {k: v for k, v in self.report.items() if k.startswith(product)}, flush=True)

    def wait(self, done: Callable[[], bool], seconds: float) -> int | None:
        started = time.monotonic()
        while time.monotonic() - started < seconds:
            if done():
                return round(time.monotonic() - started)
            time.sleep(5)
        return None

    def compare(self, emails: dict[str, str], product: str, options: list[str]) -> None:
        """The sync's own live comparison, with readers that AtlassianPeople finds by their address."""
        people = self.people(max_age=5)

        def groups_of(account: str) -> set[str]:
            found = people.account(emails[account])
            self.expect("the account of an address", found, account)
            reader = None if found is None else getattr(people, f"in_{product}")(found)
            return set() if reader is None else {g for g in reader.groups if not g.startswith("class:")}

        live: Any = jira_live if product == "jira" else confluence_live
        site = live.Site(self.url if product == "jira" else f"{self.url}/wiki", self.site)
        site.groups_of = groups_of
        if self.searched is not None:
            site.searched = partial(self.searched, site, product, emails)
        self.expect(f"the comparison of {product}", live.run(site, options), 0)


def run(lookup: Lookup, options: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--only", nargs="+", default=["find", "access", "confluence", "jira"], help="parts to run")
    p.add_argument("--wait", type=float, default=900, help="seconds a change of access may take")
    p.add_argument("--seed", type=int, default=31)
    p.add_argument("--sync", action="store_true", help="judge by searches after `wardowl sync`: see sync_live.py")
    p.add_argument("--out", help="write the counts and every difference here, as JSON")
    a = p.parse_args(options)
    if a.sync:
        import sync_live

        return sync_live.run(lookup, a.seed)
    lookup.report["seed"] = a.seed
    lookup.people().check()
    me = lookup.jira.call("GET", "/myself")["accountId"]
    other = lookup.jira.second_user(me)
    emails = lookup.addresses([me, other])
    if "find" in a.only:
        lookup.find(emails)
        print("lookups", lookup.report["lookups"], "differences", len(lookup.report["differences"]), flush=True)
    if "access" in a.only:
        for product in ("confluence", "jira"):
            lookup.take_away(other, product, a.wait)
    if "confluence" in a.only:
        lookup.compare(emails, "confluence", ["--seed", str(a.seed), "--other", other])
    if "jira" in a.only:
        lookup.compare(emails, "jira", ["--seeds", str(a.seed), "--other", other])
    print(json.dumps(lookup.report, indent=1))
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(lookup.report, f, indent=1)
    return int(bool(lookup.report["differences"]))


def main() -> None:
    names = ("URL", "EMAIL", "TOKEN", "ORGANIZATION", "ORGANIZATION_KEY")
    url, email, token, organization, key = (os.environ[f"WARDOWL_ATLASSIAN_{n}"] for n in names)
    site = httpx.Client(auth=(email, token), timeout=60)
    admin = httpx.Client(headers={"Authorization": f"Bearer {key}"}, timeout=60)
    raise SystemExit(run(Lookup(url.rstrip("/"), site, admin, organization)))


if __name__ == "__main__":
    main()
