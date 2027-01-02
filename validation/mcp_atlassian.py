"""Confluence's and Jira's chunks in `wardowl mcp`, for people who sign in with a real Keycloak (README.md, V31).

It needs what mcp_sign_in.py needs. Atlassian is played by this script: a site and the organization's API, over HTTP.
The right answers are computed without wardowl and without the store: every chunk by its distance from the question,
the ones the person may not read struck out, the first ten. Chroma's index is approximate, so the store alone can miss a
chunk. --store pgvector searches exactly, because this script drops the table's vector index.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import secrets
import ssl
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import mcp_command as v29
import mcp_sign_in as v30
import numpy as np

from wardowl import Document
from wardowl.sync import Access, AccessLevels

PEOPLE, QUESTIONS, REMEMBER, PAGE, ORGANIZATION = 12, 25, 5, 3, "0f5c-v31"
LEVELS = {"confluence": AccessLevels(3), "jira": AccessLevels(2)}
EVERYBODY = {"confluence": "class:all-licensed-users", "jira": "class:logged-in"}
SITE_TOKEN, KEY = "site-" + secrets.token_hex(12), "organization-" + secrets.token_hex(12)
TEAMS = [f"gid-{i}" for i in range(8)]


class Atlassian(BaseHTTPRequestHandler):
    """The site's two APIs and the organization's, about `people`: account id -> what Atlassian knows."""

    people: dict[str, dict] = {}  # noqa: RUF012
    down = False

    def _send(self, code: int, body: object) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.down:
            return self._send(503, {})
        if self.headers["Authorization"] != f"Bearer {KEY}":
            return self._send(401, {})
        if self.path != f"/admin/v2/orgs/{ORGANIZATION}/directories/-/users/search":
            return self._send(404, {})
        asked = {e.lower() for e in body["emails"]}
        found = [
            {
                "accountId": account,
                "accountType": "atlassian",
                "status": "active",
                "email": who["email"],
                "emailVerified": who["verified"],
                "claimStatus": "unmanaged",
            }
            for account, who in self.people.items()
            if who["email"].lower() in asked
        ]
        start = int(body.get("cursor", 0))
        links = {"next": str(start + 1)} if start + 1 < len(found) else {}
        self._send(200, {"data": found[start : start + 1], "links": links})

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        params = dict(parse_qsl(parts.query))
        if self.down:
            return self._send(503, {})
        if not self.headers["Authorization"].startswith("Basic "):
            return self._send(401, {})
        if parts.path == "/rest/api/3/mypermissions":
            return self._send(200, {"permissions": {"USER_PICKER": {"havePermission": True}}})
        if parts.path == "/wiki/rest/api/user/current":  # the credentials belong to one of the people who may use it
            own = next(a for a, who in self.people.items() if who["confluence"])
            return self._send(200, {"type": "known", "accountId": own, "accountType": "atlassian"})
        account = params.get("accountId") or params["cql"].split('"')[1]
        who = self.people[account]
        user = {"accountId": account, "accountType": "atlassian", "active": True}
        start = int(params.get("start", 0))
        self._send(
            200,
            {
                "/rest/api/3/user": user | {"applicationRoles": {"items": [{"key": "jira"}] if who["jira"] else []}},
                "/rest/api/3/user/groups": [{"groupId": g, "name": g} for g in who["groups"]],
                "/wiki/rest/api/search/user": {"results": [{"user": user}] if who["confluence"] else []},
                "/wiki/rest/api/user/memberof": {
                    "results": [{"id": g, "name": g} for g in who["groups"][start : start + PAGE]]
                },
            }[parts.path],
        )

    def log_message(self, *args: object) -> None:
        pass


class World(v29.World):
    """The company's own chunks, and as many again from Confluence and Jira."""

    def __init__(self, seed: int, accounts: list[str]) -> None:
        super().__init__(seed)
        self.rules: dict[str, tuple[str, list[Access]]] = {}
        for i in range(v29.CHUNKS):
            product = self.rng.choice(list(LEVELS))
            most = 3 if product == "confluence" else 2
            rules = [self._rule(product, accounts) for _ in range(self.rng.randint(1, most))]
            chunk = f"{product}-{i}"
            self.rules[chunk] = product, rules
            metadata = LEVELS[product].with_access({"title": f"Title {i}"}, rules)
            # A number no other chunk has: two chunks with the same words would be equally near, and either one right.
            text = " ".join([*self.rng.choices(v29.WORDS, k=6), str(v29.CHUNKS + i)])
            self.chunks.append(Document(chunk, text, metadata))
        self.by_id = {c.id: c for c in self.chunks}

    def _rule(self, product: str, accounts: list[str]) -> Access:
        groups = self.rng.sample(TEAMS, self.rng.randint(0, 3))
        if self.rng.random() < 0.4:
            groups.append(EVERYBODY[product])
        return Access(self.rng.sample(accounts, self.rng.randint(0, 2)), groups)

    def may_read(self, person: dict, chunk: str) -> bool:
        """Said without wardowl: by the company's groups, or by what the person is at Atlassian."""
        if chunk not in self.rules:
            return self.permitted(person["company"], chunk, False)
        product, rules = self.rules[chunk]
        account = person["account"]  # None unless both sides have verified the address
        who = Atlassian.people.get(account or "")
        if who is None or not who[product]:
            return False
        groups = {*who["groups"], EVERYBODY[product]}
        return all(account in rule.users or groups & set(rule.groups) for rule in rules)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pem", type=Path, required=True, help="certificate and key of both names")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--store", default="chroma", choices=["chroma", "pgvector"])
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        out = measure(args.pem.resolve(), Path(folder), args.seed, args.store)
    if args.out:
        args.out.write_text(json.dumps(out, indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8")


def measure(pem: Path, folder: Path, seed: int, kind: str) -> dict:
    trust = ssl.create_default_context(cafile=str(pem))
    rng = random.Random(seed)
    keycloak = v30.Keycloak(trust)
    keycloak.realm("acme")
    there = {g: keycloak.create("/acme/groups", {"name": g}) for g in v29.GROUPS}
    accounts = [f"7120:{secrets.token_hex(8)}" for _ in range(PEOPLE)]
    people: dict[str, dict] = {}
    for i, account in enumerate(accounts):
        name, groups = f"person{i}", rng.sample(v29.GROUPS, rng.randint(1, 4))
        sub = keycloak.person("acme", name, {g: there[g] for g in groups})
        people[name] = {"company": v29.Subject(sub, groups), "account": account, "sub": sub}
        # The first six have both products, and of the next ones each lacks something.
        facts = {"jira": i not in (6, 7), "confluence": i not in (7, 8), "verified": i != 9}
        email = f"{name}@example.com" if i % 2 else f"Person{i}@Example.com"
        Atlassian.people[account] = facts | {"email": email, "groups": rng.sample(TEAMS, rng.randint(2, 6))}
    people["person9"]["account"] = None  # Atlassian has not verified the address
    keycloak.admin("PUT", f"/acme/users/{people['person10']['sub']}", {"emailVerified": False})
    people["person10"]["account"] = None
    Atlassian.people[accounts[11]]["email"] = "somebody.else@example.com"
    people["person11"]["account"] = None
    v29.USERS[:] = [p["sub"] for p in people.values()]
    world = World(seed, accounts)
    backend, settings, extra = v29.store(kind, folder, world)
    if kind == "pgvector":
        with backend.pool.connection() as connection:
            connection.execute(f"DROP INDEX {backend.table}_embedding_hnsw")
    vectors = np.array([v29.embed(c.text) for c in world.chunks])
    site = ThreadingHTTPServer(("127.0.0.1", 0), Atlassian)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{site.server_port}"
    here = f"import wardowl.sync.atlassian as a\na._ADMIN = {address + '/admin'!r}\n"
    v29.CONTROLS |= {
        "none": here,
        "the address's verification is ignored": here
        + "import wardowl.server as s\n_was = s.OIDCAuthenticator.__init__\n"
        "def _init(self, *a, **k): _was(self, *a, **k | {'require_verified_email': False})\n"
        "s.OIDCAuthenticator.__init__ = _init",
        "access to the products is ignored": here + "P = a.AtlassianPeople\n_g = a._names\n"
        "P._jira = lambda self, i: a.Subject(i, _g(self._ask(self.base_url + '/rest/api/3/user/groups', 'user/groups', "
        "accountId=i), 'groupId') | {'class:logged-in'})\n"
        "P._confluence = lambda self, i: a.Subject(i, P._jira(self, i).groups | {'class:all-licensed-users'})",
        "the two products are mixed up": here + "P = a.AtlassianPeople\n_j = P._jira\n"
        "P._confluence = lambda self, i: (s := _j(self, i)) and a.Subject(i, s.groups | {'class:all-licensed-users'})",
    }
    command = v29.Command(folder, pem, 0, v29.listen())
    realm = f"{v30.LOGIN}/realms/acme"
    tables = (
        f'[identity]\nkind = "oidc"\nissuer = "{realm}"\naudience = "knowledge"\n'
        f'jwks_url = "{realm}/protocol/openid-connect/certs"\nscopes = ["knowledge"]\n'
        f'[atlassian]\nsite = "{address}"\nuser = "indexer@example.com"\ntoken = {{ env = "SITE_TOKEN" }}\n'
        f'organization = "{ORGANIZATION}"\norganization_key = {{ env = "ORGANIZATION_KEY" }}\n'
        f"confluence_levels = 3\njira_levels = 2\nremember = {REMEMBER}\n"
    )
    shop = f'[store]\nkind = "{kind}"\n{settings}\n'
    extra |= {"SITE_TOKEN": SITE_TOKEN, "ORGANIZATION_KEY": KEY}
    out: dict = {"seed": seed, "store": kind, "chunks": len(world.chunks)}

    def note(name: str, value: object) -> None:
        out[name] = value
        print(name, json.dumps(value, ensure_ascii=False, default=str)[:1200], flush=True)

    def right(person: dict, question: str) -> list[str]:
        near = vectors @ np.array(v29.embed(question))
        order = sorted(range(len(near)), key=lambda i: (-near[i], world.chunks[i].id))
        return [world.chunks[i].id for i in order if world.may_read(person, world.chunks[i].id)][: v29.K]

    def unlike(person: dict, question: str, shown: list[str]) -> dict:
        """One difference: the distances, and whether the store itself finds the missing chunks."""
        near = dict(zip((c.id for c in world.chunks), vectors @ np.array(v29.embed(question)), strict=True))
        wanted = right(person, question)
        missing = [c for c in wanted if c not in shown]
        plain = [hit.id for hit in backend.search(question, 200)]
        kept = {"question": question, "missing": {c: round(float(near[c]), 7) for c in missing}}
        kept |= {"instead": {c: round(float(near[c]), 7) for c in shown if c not in wanted}}
        return kept | {
            "only the order": set(wanted) == set(shown),
            "may read it": [world.may_read(person, c) for c in missing],
            "in the store's first 200 without a filter": [c in plain for c in missing],
        }

    def ask(names: list[str], questions: int) -> dict:
        found = {"answers": 0, "different": 0, "forbidden": 0, "from Atlassian": 0, "failed": []}
        for name in names:
            asked = [world.question() for _ in range(questions)]
            got = asyncio.run(v30.assistant(keycloak, name, "assistant", asked, trust))
            if "failed" in got:
                found["failed"].append(got["failed"])
            for question, answer in zip(asked, got["answers"], strict=False):
                if answer is None:
                    found["failed"].append("an error")
                    continue
                shown = [hit[0] for hit in answer[0]]
                found["answers"] += 1
                if shown != right(people[name], question):
                    found["different"] += 1
                    if len(found.setdefault("examples", [])) < 5:
                        found["examples"].append(unlike(people[name], question, shown))
                found["forbidden"] += sum(not world.may_read(people[name], chunk) for chunk in shown)
                found["from Atlassian"] += sum(chunk in world.rules for chunk in shown)
        return found

    everybody = list(people)
    with v30.Serving(command, tables, shop, extra, "none"):
        note("everybody", ask(everybody, QUESTIONS))
        note("without an account", ask(["person9", "person10", "person11"], QUESTIONS))

        # Somebody leaves every Atlassian group.
        who = Atlassian.people[accounts[0]]
        before, who["groups"] = who["groups"], []
        time.sleep(REMEMBER + 1)
        note("after leaving the groups", ask(["person0"], QUESTIONS))
        who["groups"] = before

        # Atlassian stops answering.
        time.sleep(REMEMBER + 1)
        Atlassian.down = True
        got = [
            asyncio.run(v30.assistant(keycloak, n, "assistant", [world.question()] * 3, trust)) for n in everybody[:3]
        ]
        note("while Atlassian is down", [[a if a is None else len(a[0]) for a in g["answers"]] for g in got])
        Atlassian.down = False
        note("once it answers again", ask(everybody[:3], 5))
    for control in [c for c in v29.CONTROLS if c.startswith(("the address's", "access to", "the two products"))]:
        with v30.Serving(command, tables, shop, extra, control):
            note(f"planted: {control}", ask(everybody, 8))
    text = command.log.read_text(errors="replace")
    private = [*accounts, "@example.com", v29.MARK, "eyJ", SITE_TOKEN, KEY, v29.EMBED_KEY]
    note("in the log", sorted({p[:12] for p in private if p.lower() in text.lower()}))
    note("the log's lines about addresses", text.count("no verified email address"))
    planted = [v["forbidden"] > 0 for n, v in out.items() if n.startswith("planted")]
    clean = [out[n] for n in ("everybody", "without an account", "after leaving the groups", "once it answers again")]
    passed = {
        "1 and 2": all(not r["different"] and not r["forbidden"] and not r["failed"] for r in clean)
        and out["everybody"]["answers"] == PEOPLE * QUESTIONS
        and out["everybody"]["from Atlassian"] > 0
        and out["without an account"]["from Atlassian"] == 0,
        "3": clean[2]["answers"] == QUESTIONS,
        "4": out["while Atlassian is down"] == [[None] * 3] * 3,
        "5": len(planted) == 3 and all(planted),
        "6": out["in the log"] == [],
    }
    note("passed", passed)
    return out


if __name__ == "__main__":
    sys.exit(main())
