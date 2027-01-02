"""Does the Confluence connector agree with a live Confluence Cloud site?

    python confluence_live.py --out results/confluence/live.json

It needs a test site whose plan has permissions, an administrator's API token, and a second user with
access to Confluence. WARDOWL_CONFLUENCE_URL (ending in /wiki), WARDOWL_CONFLUENCE_EMAIL and
WARDOWL_CONFLUENCE_TOKEN hold the site and the credentials. It creates two spaces, three groups and a
tree of pages and folders with random restrictions, asks Confluence whether each user may read each item
(`permission/check`), and compares that with the levels the connector reads. Then it changes
memberships, restrictions, places in the tree and space access, and compares again. It deletes only what
it created, and leaves every other group, space and page alone.

`permission/check` answers for pages and blog posts only. So each folder, whiteboard and database gets a
page of its own with no restriction, and Confluence's answer for that page is its answer for the item.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import random
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import httpx

from wardowl import Hit, Subject
from wardowl.sync import AccessLevels
from wardowl.sync.confluence import ConfluenceACL


class Site:
    searched: Callable[[list[dict], dict[str, str]], dict[tuple[str, str], bool]] | None = None
    """Set by `sync_live.py`: who finds which item, judged by searches instead of by the connector's answer."""

    def __init__(self, url: str, client: httpx.Client) -> None:
        self.url, self.client = url.rstrip("/"), client
        self.made: list[tuple[str, str]] = []  # what to delete, newest last

    def call(self, method: str, path: str, ok=(200, 201, 202, 204), **kwargs):
        for wait in (1, 2, 4, 8, 16, 32):
            r = self.client.request(method, self.url + path, **kwargs)
            if r.status_code not in (429, 502, 503):
                break
            time.sleep(float(r.headers.get("retry-after", wait)))
        if r.status_code not in ok:
            raise RuntimeError(f"{method} {path}: HTTP {r.status_code}: {r.text[:400]}")
        return r.json() if r.content else None

    def group(self, name: str) -> str:
        made = self.call("POST", "/rest/api/group", json={"name": name})
        self.made.append(("group", made["id"]))
        return made["id"]

    def member(self, group: str, user: str, inside: bool) -> None:
        if inside:
            path = f"/rest/api/group/userByGroupId?groupId={group}"
            self.call("POST", path, ok=(200, 201, 400), json={"accountId": user})  # 400: is one already
        else:
            params = {"groupId": group, "accountId": user}
            self.call("DELETE", "/rest/api/group/userByGroupId", ok=(200, 204, 404), params=params)

    def groups_of(self, user: str) -> set[str]:
        found, start = set(), 0
        while True:
            params = {"accountId": user, "start": start, "limit": 200}
            page = self.call("GET", "/rest/api/user/memberof", params=params)["results"]
            if not page:
                return found
            found.update(g["id"] for g in page)
            start += len(page)

    def may_read(self, item: str, user: str) -> bool:
        body = {"subject": {"type": "user", "identifier": user}, "operation": "read"}
        return self.call("POST", f"/rest/api/content/{item}/permission/check", json=body)["hasPermission"]

    def restrict(self, kind: str, item: str, state: str, principals: list[tuple[str, str, str]], me: str) -> None:
        """Set the entries first and the state last, so the administrator is never locked out."""
        wanted = [("user", me, "update"), *principals]
        body = {
            "permissions": [
                {
                    "operation": op,
                    "principals": [{"principalType": t, "principalId": i} for t, i, o in wanted if o == op],
                }
                for op in ("read", "update")
                if any(o == op for _, _, o in wanted)
            ]
        }
        self.call("PUT", f"/api/v2/{kind}s/{item}/permissions", json=body)
        self.call("PUT", f"/api/v2/{kind}s/{item}/restriction-state", json={"state": state})

    def move(self, item: str, parent: str) -> bool:
        """Put a page below another item. False if Confluence does not allow that move."""
        r = self.client.put(f"{self.url}/rest/api/content/{item}/move/append/{parent}")
        if r.status_code not in (200, 202, 400, 403, 404, 409, 501):
            raise RuntimeError(f"moving {item} below {parent}: HTTP {r.status_code}: {r.text[:400]}")
        return r.status_code in (200, 202)

    def second_user(self, me: str) -> str:
        """The one other person on the site. Apps are users too, of another type."""
        people, start = {}, 0
        groups: list[str] = []
        while page := self.call("GET", "/rest/api/group", params={"start": start, "limit": 200})["results"]:
            groups += [g["id"] for g in page]
            start += len(page)
        for group in groups:
            start = 0
            path = f"/rest/api/group/{group}/membersByGroupId"
            while page := self.call("GET", path, params={"start": start, "limit": 200})["results"]:
                people |= {u["accountId"]: u for u in page if u.get("accountType") == "atlassian"}
                start += len(page)
        people.pop(me, None)
        if len(people) != 1:
            raise SystemExit(
                f"Found {len(people)} other people on the site, not 1. Invite one, or pass --other <account id>."
            )
        return next(iter(people))

    def clean(self) -> None:
        for kind, name in reversed(self.made):
            try:
                if kind == "space":
                    self.call("DELETE", f"/rest/api/space/{name}", ok=(202, 404))
                else:
                    self.call("DELETE", "/rest/api/group/by-id", ok=(200, 204, 404), params={"id": name})
            except Exception as exc:
                print("not deleted:", kind, name, exc)
        for _ in range(30):  # a space is deleted in the background
            left = [n for k, n in self.made if k == "space" and self.exists(n)]
            if not left:
                break
            time.sleep(2)
        print("spaces still there:", left or "none")

    def exists(self, key: str) -> bool:
        return self.client.get(f"{self.url}/rest/api/space/{key}").status_code != 404


def main() -> None:
    url, email, token = (os.environ[f"WARDOWL_CONFLUENCE_{n}"] for n in ("URL", "EMAIL", "TOKEN"))
    raise SystemExit(run(Site(url, httpx.Client(auth=(email, token), timeout=60))))


def run(site: Site, options: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--other", help="the second user's account id, if the site has more than two people")
    p.add_argument("--items", type=int, default=24)
    p.add_argument("--kinds", default="folder,page,page", help="the kinds of item to create, in turn")
    p.add_argument("--rounds", type=int, default=6)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--settle", type=float, default=10, help="seconds to wait after a round of changes")
    p.add_argument("--keep", action="store_true", help="leave what it created on the site")
    p.add_argument("--out", help="write the counts and every difference here, as JSON")
    a = p.parse_args(options)
    rng, stamp = random.Random(a.seed), time.strftime("%m%d%H%M%S")
    me = site.call("GET", "/rest/api/user/current")["accountId"]
    a.other = a.other or site.second_user(me)
    users = {"administrator": me, "other": a.other}
    acl = AccessLevels(8)
    confluence = ConfluenceACL(site.client, site.url)
    print("mode", site.call("GET", "/api/v2/space-role-mode"))
    roles = {r["name"]: r for r in site.call("GET", "/api/v2/space-roles?limit=250")["results"]}
    print("roles", json.dumps({n: r["spacePermissions"] for n, r in roles.items()})[:1500])
    seen, wrong, moves, deepest = collections.Counter(), [], collections.Counter(), 0
    try:
        groups = [site.group(f"wardowl-test-{stamp}-{n}") for n in "abc"]
        spaces = []
        for n in "12":
            body = {"name": f"wardowl test {stamp} {n}", "key": f"WT{stamp}{n}", "createPrivateSpace": True}
            made = site.call("POST", "/api/v2/spaces", json=body)
            site.made.append(("space", body["key"]))
            spaces.append(made["id"])
        items: list[dict] = []
        kinds = a.kinds.split(",")
        for n in range(a.items):
            space = rng.choice(spaces)
            above = [i for i in items if i["space"] == space and i["kind"] != "blogpost"]
            parent = rng.choice(above) if above and rng.random() < 0.8 else None
            kind = kinds[n % len(kinds)]
            if kind == "blogpost":  # in no tree
                parent = None
            body = {"spaceId": space, "title": f"{kind} {n}"} | ({"parentId": parent["id"]} if parent else {})
            made = site.call("POST", f"/api/v2/{kind}s", json=body)
            items.append({"kind": kind, "id": made["id"], "space": space, "parent": parent and parent["id"]})
            if kind not in (
                "page",
                "blogpost",
            ):  # Confluence is asked about this page, which nothing below restricts or moves
                body = {"spaceId": space, "title": f"inside {kind} {n}", "parentId": made["id"]}
                page = site.call("POST", "/api/v2/pages", json=body)
                items[-1]["asked"] = page["id"]
                items.append(
                    {"kind": "page", "id": page["id"], "space": space, "parent": made["id"], "left alone": True}
                )
        ours_to_change = [i for i in items if "left alone" not in i]
        by_id = {i["id"]: i for i in items}

        def move_page() -> None:
            page = rng.choice([i for i in ours_to_change if i["kind"] == "page"])
            target = rng.choice([i for i in items if i["space"] == page["space"] and i["kind"] != "blogpost"])
            above = target
            while above is not None and above is not page:
                above = by_id.get(above["parent"])
            if above is page or target["id"] == page["parent"]:
                return
            done = site.move(page["id"], target["id"])
            moves[f"page below {target['kind']}", "moved" if done else "refused"] += 1
            if done:
                page["parent"] = target["id"]

        def shuffle_space(space: str) -> None:
            choices = [("ACCESS_CLASS", "all-licensed-users"), ("USER", a.other), *(("GROUP", g) for g in groups)]
            chosen = rng.sample(choices, rng.randint(0, 2))
            body = [{"principal": {"principalType": t, "principalId": i}} for t, i in choices]  # no role: none
            for entry, choice in zip(body, choices, strict=True):
                if choice in chosen:
                    entry["roleId"] = roles[rng.choice(["Viewer", "Collaborator"])]["id"]
            site.call("POST", f"/api/v2/spaces/{space}/role-assignments", json=body)

        def shuffle_item(item: dict) -> None:
            state = rng.choice(["OPEN", "EDIT_RESTRICTED", "VIEW_RESTRICTED"])
            pool = [("user", a.other), *(("group", g) for g in groups)]
            entries = [(t, i, rng.choice(["read", "update"])) for t, i in rng.sample(pool, rng.randint(0, 2))]
            site.restrict(item["kind"], item["id"], state, entries, me)

        for round_ in range(a.rounds):
            for group in groups:
                site.member(group, a.other, rng.random() < 0.5)
            for space in spaces:
                shuffle_space(space)
            for item in ours_to_change if round_ == 0 else rng.sample(ours_to_change, len(ours_to_change) // 3):
                shuffle_item(item)
            for _ in range(4 if round_ else 0):
                move_page()
            time.sleep(a.settle)
            told = site.searched(items, users) if site.searched else {}
            found = {}
            for kind in set(kinds) | {"page"}:
                found |= confluence.access_many([i["id"] for i in items if i["kind"] == kind], kind)
            subjects = {n: Subject(u, {*site.groups_of(u), "class:all-licensed-users"}) for n, u in users.items()}
            pairs = [(item, name) for item in items for name in users]
            with ThreadPoolExecutor(6) as pool:
                answers = list(pool.map(lambda p: site.may_read(p[0].get("asked", p[0]["id"]), users[p[1]]), pairs))
            for (item, name), theirs in zip(pairs, answers, strict=True):
                levels = found[item["id"]]
                deepest = max(deepest, len(levels))
                if not acl.fits(levels):
                    raise RuntimeError(f"{len(levels)} levels do not fit in {acl}")
                hit = Hit(item["id"], "", 1.0, acl.with_access({}, levels))
                ours = told.get((item["id"], name), acl.authorizer().check(subjects[name], [hit])[0])
                seen[name, item["kind"], "reads" if theirs else "does not read"] += 1
                if ours != theirs:
                    what = "OVER-GRANT" if ours else "kept out"
                    wrong.append({"round": round_, "user": name, "what": what, **item, "levels": str(levels)})
            print("round", round_, {" ".join(k): v for k, v in seen.items()}, "differences", len(wrong), flush=True)
    finally:
        if not a.keep:
            site.clean()
    counts = {"compared": seen, "moves": moves}
    report = {"seed": a.seed, "rounds": a.rounds} | {
        n: {" ".join(k): v for k, v in c.items()} for n, c in counts.items()
    }
    report |= {"most levels": deepest, "differences": wrong}
    print(json.dumps(report, indent=1))
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=1)
    return int(bool(wrong))


if __name__ == "__main__":
    main()
