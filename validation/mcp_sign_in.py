"""Signing in to `wardowl mcp` through a real Keycloak (README.md, V30). Linux only.

Keycloak runs at https://login.test:8543, and a proxy at https://knowledge.test:8443 hands every request on to the
command, both with the certificate in --pem. The two names must lead to this machine. An MCP client is given the
server's address and the id of an application registered in Keycloak, and has to find everything else itself. Instead
of a person, `browse` fills in Keycloak's own login page.

With --hydra, a second provider, whose address has no path: Ory Hydra at https://login.test:9443, through the same proxy
and with hydra.yml. It leaves the login page to an application of the company's own, which this script plays.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import html
import json
import re
import secrets
import ssl
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx2
import mcp_command as v29
from mcp import Client, StdioServerParameters
from mcp.client.auth import OAuthClientProvider
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata

from wardowl import MetadataACLAuthorizer, PermissionedRetriever, Subject

LOGIN, SERVER, PORT = "https://login.test:8543", "https://knowledge.test:8443/mcp", 8000
HYDRA, HYDRA_ADMIN = "https://login.test:9443", "http://127.0.0.1:4445/admin"
BACK = "http://127.0.0.1:3339/callback"
PEOPLE, QUESTIONS, LIFE = 12, 25, 60
v29.CONTROLS["the audience is not checked"] = (
    "import jwt\n_was = jwt.decode\n"
    "def _any(*a, **k):\n    k['options'] = {**k.get('options', {}), 'verify_aud': False}\n    return _was(*a, **k)\n"
    "jwt.decode = _any"
)
v29.CONTROLS["the provider's address ends in a slash"] = (  # as in wardowl 3.8.0
    "from mcp.server.auth.settings import AuthSettings as A\nfrom pydantic import AnyHttpUrl\n_was = A.model_validate\n"
    "A.model_validate = lambda d: _was(d | {'issuer_url': AnyHttpUrl(d['issuer_url'])})"
)


class Keycloak:
    """What an administrator does in Keycloak's console, through the API the console uses."""

    def __init__(self, trust: ssl.SSLContext) -> None:
        self.trust = trust
        self.web = httpx2.Client(verify=trust, timeout=60)
        self.passwords: dict[str, str] = {}

    def admin(self, method: str, path: str, body: object = None) -> httpx2.Response:
        form = {"grant_type": "password", "client_id": "admin-cli", "username": "admin", "password": "admin"}
        token = self.web.post(f"{LOGIN}/realms/master/protocol/openid-connect/token", data=form).json()["access_token"]
        answer = self.web.request(
            method, f"{LOGIN}/admin/realms{path}", json=body, headers={"Authorization": f"Bearer {token}"}
        )
        if answer.status_code >= 400:
            raise SystemExit(f"Keycloak: {method} {path}: {answer.status_code} {answer.text[:300]}")
        return answer

    def create(self, path: str, body: dict) -> str:
        return self.admin("POST", path, body).headers["Location"].rsplit("/", 1)[-1]

    def realm(self, name: str) -> None:
        self.admin("POST", "", {"realm": name, "enabled": True, "accessTokenLifespan": LIFE})
        scope = self.create(
            f"/{name}/client-scopes",
            {"name": "knowledge", "protocol": "openid-connect", "attributes": {"include.in.token.scope": "true"}},
        )
        audience = {"included.custom.audience": "knowledge", "access.token.claim": "true"}
        groups = {"claim.name": "groups", "full.path": "false", "access.token.claim": "true"}
        for mapper, kind, settings in (
            ("audience", "oidc-audience-mapper", audience),
            ("groups", "oidc-group-membership-mapper", groups),
        ):
            body = {"name": mapper, "protocol": "openid-connect", "protocolMapper": kind, "config": settings}
            self.create(f"/{name}/client-scopes/{scope}/protocol-mappers/models", body)
        for client, kind in (("assistant", "optional"), ("always", "default"), ("wiki", None)):
            made = {
                "clientId": client,
                "publicClient": True,
                "standardFlowEnabled": True,
                "redirectUris": ["http://127.0.0.1/*", "http://localhost/*"],
                "attributes": {"pkce.code.challenge.method": "S256"},
            }
            there = self.create(f"/{name}/clients", made)
            if kind:
                self.admin("PUT", f"/{name}/clients/{there}/{kind}-client-scopes/{scope}")

    def person(self, realm: str, name: str, groups: dict[str, str]) -> str:
        """Returns Keycloak's own id for the person, which is the token's `sub`."""
        who = {"username": name, "enabled": True, "firstName": name, "lastName": "Test", "email": f"{name}@example.com"}
        there = self.create(f"/{realm}/users", who | {"emailVerified": True})
        self.passwords[name] = "pw-" + secrets.token_hex(12)
        body = {"type": "password", "value": self.passwords[name], "temporary": False}
        self.admin("PUT", f"/{realm}/users/{there}/reset-password", body)
        for group in groups.values():
            self.admin("PUT", f"/{realm}/users/{there}/groups/{group}")
        return there

    def browse(self, address: str, name: str) -> dict[str, str]:
        """Follow a sign-in as a browser would. Returns what Keycloak sends back to the application."""
        with httpx2.Client(verify=self.trust, timeout=60) as web:
            page = web.get(address)
            for _ in range(8):
                if page.is_redirect:
                    to = urljoin(str(page.url), page.headers["location"])
                    if to.startswith(("http://127.0.0.1", "http://localhost")):
                        return {k: v[0] for k, v in parse_qs(urlsplit(to).query).items()} | {"to": to}
                    page = web.get(to)
                    continue
                form = re.search(r'<form[^>]*action="([^"]+)"', page.text)
                if form is None:
                    text = " ".join(re.sub(r"<(script|style).*?</\1>|<[^>]+>", " ", page.text, flags=re.S).split())
                    return {"error": f"page {page.status_code}: {text[:300]}"}
                fields = dict(re.findall(r'<input[^>]*type="hidden"[^>]*name="([^"]+)"[^>]*value="([^"]*)"', page.text))
                if 'name="password"' in page.text:
                    fields |= {"username": name, "password": self.passwords[name]}
                elif 'name="accept"' in page.text:
                    fields |= {"accept": "Yes"}
                page = web.post(urljoin(str(page.url), html.unescape(form[1])), data=fields)
        return {"error": "no end to the sign-in"}

    def tokens(self, name: str, client: str, scope: str, realm: str = "acme") -> dict:
        """A sign-in of the script's own, for the tokens an MCP client would not hand over."""
        proof = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(proof.encode()).digest()).decode().rstrip("=")
        ask = {"response_type": "code", "client_id": client, "redirect_uri": BACK, "scope": scope, "state": "s"}
        ask |= {"code_challenge": challenge, "code_challenge_method": "S256"}
        base = f"{LOGIN}/realms/{realm}/protocol/openid-connect"
        back = self.browse(f"{base}/auth?{urlencode(ask)}", name)
        if "code" not in back:
            raise SystemExit(f"{client}, {scope}: {back}")
        form = {"grant_type": "authorization_code", "client_id": client, "redirect_uri": BACK, "code": back["code"]}
        return self.web.post(f"{base}/token", data=form | {"code_verifier": proof}).json()

    def renew(self, refresh: str) -> httpx2.Response:
        form = {"grant_type": "refresh_token", "client_id": "assistant", "refresh_token": refresh}
        return self.web.post(f"{LOGIN}/realms/acme/protocol/openid-connect/token", data=form)


class Hydra:
    """Ory Hydra, and the company's login application it asks who a person is."""

    def __init__(self, trust: ssl.SSLContext, people: dict[str, Subject]) -> None:
        self.trust, self.people = trust, people
        made = {
            "client_id": "assistant",
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "redirect_uris": [BACK, *(f"http://{host}:3334/oauth/callback" for host in ("localhost", "127.0.0.1"))],
            "scope": "openid offline_access",
            "audience": ["knowledge"],
        }
        httpx2.post(f"{HYDRA_ADMIN}/clients", json=made).raise_for_status()

    def accept(self, kind: str, challenge: str, name: str) -> str:
        there, which = f"{HYDRA_ADMIN}/oauth2/auth/requests/{kind}", {f"{kind}_challenge": challenge}
        who = self.people[name]
        body: dict = {"subject": who.id}
        if kind == "consent":
            asked = httpx2.get(there, params=which).raise_for_status().json()["requested_scope"]
            body = {"grant_scope": asked, "grant_access_token_audience": ["knowledge"]}
            body |= {"session": {"access_token": {"groups": sorted(who.groups)}}}
        return httpx2.put(f"{there}/accept", params=which, json=body).raise_for_status().json()["redirect_to"]

    def browse(self, address: str, name: str) -> dict[str, str]:
        with httpx2.Client(verify=self.trust, timeout=60) as web:
            page = web.get(address)
            for _ in range(8):
                if not page.is_redirect:
                    return {"error": f"page {page.status_code}: {page.text[:300]}"}
                to = urljoin(str(page.url), page.headers["location"])
                query = {k: v[0] for k, v in parse_qs(urlsplit(to).query).items()}
                if to.startswith(("http://127.0.0.1", "http://localhost")):
                    return query | {"to": to}
                for kind in ("login", "consent"):
                    if f"{kind}_challenge" in query:
                        to = self.accept(kind, query[f"{kind}_challenge"], name)
                page = web.get(to)
        return {"error": "no end to the sign-in"}


class Store:
    """What an MCP client remembers between requests."""

    def __init__(self, client: str | None) -> None:
        self.tokens = None
        self.client = None
        if client is not None:
            self.client = OAuthClientInformationFull(
                client_id=client, redirect_uris=[BACK], token_endpoint_auth_method="none"
            )

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens) -> None:
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, client_info) -> None:
        self.client = client_info


async def assistant(provider: Keycloak | Hydra, name: str, client: str | None, questions: list[str], trust) -> dict:
    """The MCP SDK's own client, which knows the server's address. Returns what it asked for and what it got."""
    seen: dict = {"scope": None, "answers": []}

    async def go(address: str) -> None:
        seen["scope"] = parse_qs(urlsplit(address).query).get("scope", [None])[0]
        seen["back"] = await asyncio.to_thread(provider.browse, address, name)

    async def came_back() -> AuthorizationCodeResult:
        back = seen["back"]
        if "code" not in back:
            raise RuntimeError(f"no sign-in: {back}")
        return AuthorizationCodeResult(code=back["code"], state=back.get("state"), iss=back.get("iss"))

    store = Store(client)
    about = OAuthClientMetadata(client_name="V30", redirect_uris=[BACK], token_endpoint_auth_method="none")
    sign_in = OAuthClientProvider(SERVER, about, store, go, came_back)
    try:
        async with (
            httpx2.AsyncClient(auth=sign_in, verify=trust, timeout=60) as web,
            Client(streamable_http_client(SERVER, http_client=web)) as mcp,
        ):
            for question in questions:
                seen["answers"].append(await v29.ask(mcp, question))
    except BaseException as exc:
        while isinstance(exc, BaseExceptionGroup):
            exc = exc.exceptions[0]
        seen["failed"] = f"{type(exc).__name__}: {exc}"[:400]
    seen["tokens"] = store.tokens
    return seen


def status(bearer: str | None, trust) -> int:
    call = {"name": "search", "arguments": {"query": f"{v29.MARK} refused"}}
    headers = {"Accept": "application/json, text/event-stream"}
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    return httpx2.post(SERVER, json=body, headers=headers, verify=trust, timeout=60).status_code


def claims(token: str) -> dict:
    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


class Serving(v29.Serving):
    """The command behind the proxy."""

    def __init__(self, command, identity: str, store: str, extra: dict, control: str | None = None) -> None:
        super().__init__(command, PORT, [], extra, control)
        server = f'[server]\ntransport = "http"\nport = {PORT}\npublic_url = "{SERVER}"\n'
        tables = ('[permissions]\nkind = "chunks"\n', identity, store, server)
        self.program = command.program(command.file(*tables), control)


async def remote(provider: Keycloak | Hydra, name: str, question: str, pem: Path, folder: Path) -> dict:
    """`mcp-remote`, through which desktop assistants reach a server with a sign-in. It prints the address to open."""
    log = folder / "mcp-remote.log"
    log.write_text("")
    known = {"client_id": "assistant"}
    args = ["-y", "mcp-remote", SERVER, "3334", "--static-oauth-client-info", json.dumps(known)]
    env = {"NODE_EXTRA_CA_CERTS": str(pem), "MCP_REMOTE_CONFIG_DIR": str(folder / "mcp-auth"), "BROWSER": "/bin/true"}
    env |= {k: v for k, v in v29.os.environ.items() if k in ("PATH", "HOME")}

    async def person() -> None:
        asked = re.compile(r"https://login\.test:\S+/auth\?\S*response_type=code\S*")
        for _ in range(600):
            if found := asked.search(log.read_text()):
                back = await asyncio.to_thread(provider.browse, found[0], name)
                if "to" in back:
                    await asyncio.to_thread(httpx2.get, back["to"], timeout=30)
                return
            await asyncio.sleep(0.2)

    opener = asyncio.create_task(person())
    try:
        with open(log, "a") as errors:
            program = StdioServerParameters(command="npx", args=args, env=env)
            async with asyncio.timeout(180), Client(stdio_client(program, errlog=errors)) as mcp:
                return {"answer": await v29.ask(mcp, question)}
    except BaseException as exc:
        while isinstance(exc, BaseExceptionGroup):
            exc = exc.exceptions[0]
        text = re.sub(r"(code|token|state|challenge)=[^&\s]+", r"\1=...", log.read_text())
        return {"failed": f"{type(exc).__name__}: {exc}"[:300], "log": text[-1500:]}
    finally:
        opener.cancel()


def second(pem: Path, folder: Path, seed: int) -> dict:
    """A provider whose address has no path."""
    trust = ssl.create_default_context(cafile=str(pem))
    world = v29.World(seed)
    readers = [world.reader() for _ in range(2)]
    hydra = Hydra(trust, {f"person{i}": Subject(who.id, who.groups) for i, who in enumerate(readers)})
    backend, settings, extra = v29.store("chroma", folder, world)
    library = PermissionedRetriever(backend, MetadataACLAuthorizer())
    command = v29.Command(folder, pem, 0, v29.listen())
    shop = f'[store]\nkind = "chroma"\n{settings}\n'
    oidc = (
        f'[identity]\nkind = "oidc"\nissuer = "{HYDRA}"\naudience = "knowledge"\n'
        f'jwks_url = "{HYDRA}/.well-known/jwks.json"\n'
    )
    out: dict = {"hydra": httpx2.get(f"{HYDRA_ADMIN.removesuffix('/admin')}/version").json(), "seed": seed}
    asked = [world.question() for _ in range(QUESTIONS)]
    for name, control in (("as it is", None), ("control", "the provider's address ends in a slash")):
        for (who, reader), client in zip(hydra.people.items(), ("the SDK's client", "mcp-remote"), strict=True):
            with Serving(command, oidc, shop, extra, control):
                if client == "mcp-remote":
                    (folder / name).mkdir()
                    got = asyncio.run(remote(hydra, who, asked[0], pem, folder / name))
                    answers = [got["answer"]] if got.get("answer") is not None else []
                else:
                    got = asyncio.run(assistant(hydra, who, "assistant", asked, trust))
                    answers = got["answers"]
            row = {"failed": got.get("failed"), "asked for": got.get("scope"), "answered": len(answers)}
            if answers:
                row |= v29.compare(world, client, [(reader, q) for q in asked[: len(answers)]], answers, library, False)
            elif "log" in got:
                row["log"] = got["log"]
            out[f"{name}: {client}"] = row
            print(name, client, json.dumps(row, default=str)[:1500], flush=True)
    return out


def measure(pem: Path, folder: Path, seed: int) -> dict:
    trust = ssl.create_default_context(cafile=str(pem))
    keycloak = Keycloak(trust)
    for realm in ("acme", "globex"):
        keycloak.realm(realm)
    there = {g: keycloak.create("/acme/groups", {"name": g}) for g in v29.GROUPS}
    rng = v29.random.Random(seed)
    people = {}
    for i in range(PEOPLE):
        groups = rng.sample(v29.GROUPS, rng.randint(1, 4))
        people[f"person{i}"] = Subject(keycloak.person("acme", f"person{i}", {g: there[g] for g in groups}), groups)
    keycloak.person("globex", "stranger", {})
    v29.USERS[:] = [who.id for who in people.values()]  # the chunks name people by Keycloak's ids
    world = v29.World(seed)
    backend, settings, extra = v29.store("chroma", folder, world)
    library = PermissionedRetriever(backend, MetadataACLAuthorizer())
    command = v29.Command(folder, pem, 0, v29.listen())
    shop = f'[store]\nkind = "chroma"\n{settings}\n'
    oidc = (
        f'[identity]\nkind = "oidc"\nissuer = "{LOGIN}/realms/acme"\naudience = "knowledge"\n'
        f'jwks_url = "{LOGIN}/realms/acme/protocol/openid-connect/certs"\n'
    )
    scopes = 'scopes = ["knowledge"]\n'
    out: dict = {"keycloak": keycloak.admin("GET", "").status_code, "seed": seed}

    def note(name: str, value: object) -> None:
        out[name] = value
        print(name, json.dumps(value, ensure_ascii=False, default=str)[:900], flush=True)

    def run(name: str, client: str | None, questions: list[str]) -> dict:
        return asyncio.run(assistant(keycloak, name, client, questions, trust))

    def short(got: dict) -> dict:
        token = claims(got["tokens"].access_token) if got["tokens"] else {}
        kept = {k: token.get(k) for k in ("aud", "scope")} | {"groups": len(token.get("groups", []))}
        answered = sum(a is not None for a in got["answers"])
        return {"asked for": got["scope"], "token": kept, "answered": answered, "failed": got.get("failed")}

    question = world.question()
    with Serving(command, oidc, shop, extra):
        note(
            "no scopes named: scope attached to the application as optional",
            short(run("person0", "assistant", [question])),
        )
        note("no scopes named: scope attached as default", short(run("person0", "always", [question])))
    with Serving(command, oidc + scopes, shop, extra):
        note("scopes named: optional", short(run("person0", "assistant", [question])))
        note("scopes named: an application that registers itself", short(run("person0", None, [question])))
        whole = {"cases": 0, "signed_in": 0}
        cases, got = [], []
        for name, who in people.items():
            asked = [world.question() for _ in range(QUESTIONS)]
            answer = run(name, "assistant", asked)
            whole["signed_in"] += "failed" not in answer
            cases += [(who, q) for q in asked]
            got += answer["answers"] + [None] * (QUESTIONS - len(answer["answers"]))
        note("answers", whole | v29.compare(world, "answers", cases, got, library, False))
        other = asyncio.run(remote(keycloak, "person1", question, pem, folder))
        same = (
            other.get("answer") is not None
            and v29.compare(world, "mcp-remote", [(people["person1"], question)], [other["answer"]], library, False)[
                "differences"
            ]
            == 0
        )
        note("mcp-remote", {"same": same} | {k: v for k, v in other.items() if k != "answer"})

        before = v29.Endpoint.asked
        good = keycloak.tokens("person2", "assistant", "openid knowledge")
        head, _, mark = good["access_token"].split(".")
        forged = claims(good["access_token"]) | {"groups": v29.GROUPS}
        changed = base64.urlsafe_b64encode(json.dumps(forged).encode()).decode().rstrip("=")
        bad = {
            "no token": None,
            "another application's": keycloak.tokens("person2", "wiki", "openid")["access_token"],
            "the ID token": good["id_token"],
            "another realm's": keycloak.tokens("stranger", "assistant", "openid knowledge", "globex")["access_token"],
            "groups added": f"{head}.{changed}.{mark}",
        }
        codes = {name: status(token, trust) for name, token in bad.items()}
        note(
            "refused",
            {"codes": codes, "embedded": v29.Endpoint.asked - before, "good": status(good["access_token"], trust)},
        )

        # A person leaves a group, and is switched off later.
        gone = max(people, key=lambda n: len(people[n].groups))
        who = people[gone]
        tokens = keycloak.tokens(gone, "assistant", "openid knowledge")
        group = sorted(who.groups)[0]
        keycloak.admin("DELETE", f"/acme/users/{who.id}/groups/{there[group]}")
        fewer = Subject(who.id, who.groups - {group})
        tokens = keycloak.renew(tokens["refresh_token"]).json()
        asked = [world.question() for _ in range(QUESTIONS)]

        async def with_token(token: str) -> list:
            headers = {"Authorization": f"Bearer {token}"}
            async with (
                httpx2.AsyncClient(headers=headers, verify=trust, timeout=60) as web,
                Client(streamable_http_client(SERVER, http_client=web)) as mcp,
            ):
                return [await v29.ask(mcp, q) for q in asked]

        left = v29.compare(
            world,
            "after leaving a group",
            [(fewer, q) for q in asked],
            asyncio.run(with_token(tokens["access_token"])),
            library,
            False,
        )
        old = v29.compare(
            world,
            "the same answers against the old groups",
            [(who, q) for q in asked],
            asyncio.run(with_token(tokens["access_token"])),
            library,
            False,
        )
        keycloak.admin("PUT", f"/acme/users/{who.id}", {"enabled": False})
        renewed = keycloak.renew(tokens["refresh_token"]).status_code
        before, still = v29.Endpoint.asked, status(tokens["access_token"], trust)
        during = v29.Endpoint.asked - before
        time.sleep(max(0, claims(tokens["access_token"])["exp"] - time.time()) + 2)
        before, ended = v29.Endpoint.asked, status(tokens["access_token"], trust)
        note(
            "left",
            {
                "differences": left["differences"],
                "leaks": left["leaks"],
                "against_old_groups": old["differences"],
                "new token once disabled": renewed,
                "before expiry": [still, during],
                "after expiry": [ended, v29.Endpoint.asked - before],
            },
        )

        # The provider withdraws its signing key. A token it signed lives longer than the command keeps the keys.
        client = keycloak.admin("GET", "/acme/clients?clientId=assistant").json()[0]
        client["attributes"]["access.token.lifespan"] = "1800"
        keycloak.admin("PUT", f"/acme/clients/{client['id']}", client)
        long = keycloak.tokens("person2", "assistant", "openid knowledge")["access_token"]
        kinds = "type=org.keycloak.keys.KeyProvider"
        rsa = [
            c for c in keycloak.admin("GET", f"/acme/components?{kinds}").json() if c["providerId"] == "rsa-generated"
        ]
        new = {"name": "new", "providerId": "rsa-generated", "providerType": "org.keycloak.keys.KeyProvider"}
        keycloak.create(
            "/acme/components", new | {"config": {"priority": ["200"], "enabled": ["true"], "active": ["true"]}}
        )
        for old_key in rsa:
            keycloak.admin("DELETE", f"/acme/components/{old_key['id']}")
        start = time.time()
        fresh = keycloak.tokens("person2", "assistant", "openid knowledge")["access_token"]
        waits = {}
        for name, token, want in (
            ("a token of the new key is taken after", fresh, 200),
            ("one of the withdrawn key refused after", long, 401),
        ):
            while (code := status(token, trust)) != want and time.time() - start < 400:
                time.sleep(3)
            waits[name] = [code, round(time.time() - start)]
        note("keys", waits)

    controls: dict = {}
    stays = next(n for n, who in people.items() if n != gone and len(who.groups) > 1)
    with Serving(command, oidc + scopes, shop, extra, "the audience is not checked"):
        token = keycloak.tokens("person2", "wiki", "openid")["access_token"]
        controls["another application's token, with no audience check"] = status(token, trust)
    with Serving(command, oidc + scopes + 'groups_claim = "nothing"\n', shop, extra):
        asked = [world.question() for _ in range(QUESTIONS)]
        answer = run(stays, "assistant", asked)
        against = [(people[stays], q) for q in asked]
        controls["groups are not read"] = v29.compare(world, "control", against, answer["answers"], library, False)[
            "differences"
        ]
    note("controls", controls)
    log = command.log.read_text()
    secret = [*keycloak.passwords.values(), v29.MARK, v29.EMBED_KEY, "eyJ", "code=", *v29.GROUPS[20:]]
    note("said", [s[:12] for s in secret if s in log])
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pem", type=Path, required=True, help="certificate and key of both names")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--hydra", action="store_true", help="only the second provider")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        out = (second if args.hydra else measure)(args.pem.resolve(), Path(folder), args.seed)
    if args.out:
        args.out.write_text(json.dumps(out, indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8")


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(main())
