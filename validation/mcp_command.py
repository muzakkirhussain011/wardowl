"""`wardowl mcp` against the same objects built in Python, on real stores (README.md, V29). Linux only.

The stores must be running on the ports below. For each one the script loads a random world, starts the command from a
configuration file as a user would, asks it questions through the MCP SDK's own client, and compares every answer with
`PermissionedRetriever` and with an oracle that reads the permissions itself. Keys come from an HTTPS endpoint whose
certificate the command trusts through SSL_CERT_FILE, and questions are embedded over HTTP.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import hashlib
import http.client
import ipaddress
import json
import os
import random
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx2
import jwt
import numpy as np
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from wardowl import AllOf, Document, MetadataACLAuthorizer, PermissionedRetriever, Subject, TenantAuthorizer

DIM, CHUNKS, TENANTS, K = 32, 4000, ("acme", "globex", "initech"), 10
GROUPS = [f"team-{i}" for i in range(20)] + ["Human Resources", 'the "board"', "Zoë's", "a,b", "*x", "düsseldorf/büro"]
USERS = [f"user-{i}" for i in range(50)] + ["ann@example.com", "o'neill", "Zoë", "auth0|5f7c", "a b"]
WORDS = [w + "s" for w in ("leave", "budget", "review", "trip", "laptop", "contract", "supplier", "holiday", "bonus")]
SCORE = 1e-5  # Elasticsearch's own scores for one question move by up to a millionth over minutes (README.md, V29)
MARK = "qmark"  # every question starts with it, so a question in any output is found
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
EMBED_KEY, FGA_KEY = "embed-5dd0c1", "fga-91ab7e"
DSN = os.environ.get("WARDOWL_TEST_DATABASE_URL", "postgresql://bench:bench@localhost/bench")
PORTS = {"qdrant": 6333, "elasticsearch": 9200, "opensearch": 9201}
FGA = "http://127.0.0.1:18080"


def embed(text: str) -> list[float]:
    """A direction that depends on the words, so texts that share some are near each other."""
    total = np.zeros(DIM)
    for word in text.split():
        seed = int.from_bytes(hashlib.sha256(word.encode()).digest()[:8], "big")
        total += np.random.default_rng(seed).standard_normal(DIM)
    return [float(x) for x in (total / np.linalg.norm(total)).astype("float32")]


class Endpoint(BaseHTTPRequestHandler):
    """The embedding service, and the identity provider's keys."""

    asked = 0
    lock = threading.Lock()

    def _send(self, code: int, body: object) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with Endpoint.lock:
            Endpoint.asked += 1
        good = self.headers.get("Authorization") == f"Bearer {EMBED_KEY}" and body["model"] == "small"
        self._send(200 if good else 401, {"data": [{"embedding": embed(body["input"])}]} if good else {})

    def do_GET(self) -> None:
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
        self._send(200, {"keys": [public | {"kid": "k1", "alg": "RS256", "use": "sig"}]})

    def log_message(self, *args: object) -> None:
        pass


def listen(certificate: Path | None = None) -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    if certificate is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(certificate)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_port


def certificate(folder: Path, hosts: tuple[str, ...] = ("localhost",)) -> Path:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    today = datetime.datetime.now(datetime.UTC)
    names = [*map(x509.DNSName, hosts), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(today - datetime.timedelta(days=1))
        .not_valid_after(today + datetime.timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    plain = serialization.NoEncryption()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, plain)
    path = folder / "idp.pem"
    path.write_bytes(made.public_bytes(serialization.Encoding.PEM) + pem)
    return path


class World:
    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.chunks = [self._chunk(i) for i in range(CHUNKS)]
        self.by_id = {c.id: c for c in self.chunks}

    def _chunk(self, i: int) -> Document:
        rng = self.rng
        meta: dict = {"tenant": rng.choice(TENANTS), "title": f"Title {i}", "doc_id": f"d{i}"}
        if rng.random() > 0.05:  # the others carry no permissions, so nobody may read them
            meta["allowed_groups"] = rng.sample(GROUPS, rng.randint(0, 3)) + (["*"] if rng.random() < 0.05 else [])
            meta["allowed_users"] = rng.sample(USERS, rng.randint(0, 2))
        return Document(f"c{i}", " ".join(rng.choices(WORDS, k=6)) + f" {i}", meta)

    def reader(self) -> Subject:
        groups = self.rng.sample(GROUPS, self.rng.randint(0, 4))
        return Subject(self.rng.choice(USERS), groups, {"tenant": self.rng.choice(TENANTS)})

    def question(self) -> str:
        return " ".join([MARK, *self.rng.choices(WORDS, k=3)])

    def permitted(self, who: Subject, chunk: str, tenant: bool) -> bool:
        meta = self.by_id[chunk].metadata
        groups = set(meta.get("allowed_groups", ()))
        allowed = who.id in meta.get("allowed_users", ()) or bool(groups & who.groups) or "*" in groups
        return allowed and (not tenant or meta["tenant"] == who.attributes["tenant"])


def store(name: str, folder: Path, world: World):
    """Fill a store as its guide says. Returns the backend, its [store] table, and what the environment holds."""
    texts = [embed(c.text) for c in world.chunks]
    table = f"wardowl_v29_{name}"
    if name == "pgvector":
        from psycopg_pool import ConnectionPool

        from wardowl.backends.pgvector import PgVectorBackend, create_schema

        pool = ConnectionPool(DSN, open=True)
        with pool.connection() as connection:
            connection.execute(f"DROP TABLE IF EXISTS {table}")
        create_schema(pool, DIM, table=table)
        backend = PgVectorBackend(pool, embed, table=table)
        backend.add(world.chunks, texts)
        return backend, f'dsn = {{ env = "DSN" }}\ntable = "{table}"', {"DSN": DSN}
    if name == "chroma":
        import chromadb

        from wardowl.backends.chroma import ChromaBackend

        shutil.rmtree(folder / "chroma", ignore_errors=True)
        client = chromadb.PersistentClient(path=str(folder / "chroma"))
        backend = ChromaBackend(client.create_collection("docs", embedding_function=None), embed)
        backend.add(world.chunks, texts)
        return backend, f'path = "{folder}/chroma"\ncollection = "docs"', {}
    url = f"http://127.0.0.1:{PORTS[name]}"
    if name == "qdrant":
        from qdrant_client import QdrantClient

        from wardowl.backends.qdrant import QdrantBackend, create_collection

        client = QdrantClient(url=url, timeout=30)
        client.delete_collection(table)
        create_collection(client, table, DIM)
        backend = QdrantBackend(client, table, embed)
        backend.add(world.chunks, texts)
        return backend, f'url = "{url}"\ncollection = "{table}"', {}
    if name == "elasticsearch":
        from elasticsearch import Elasticsearch

        from wardowl.backends.elasticsearch import ElasticsearchBackend as Backend
        from wardowl.backends.elasticsearch import create_index

        client = Elasticsearch(url, request_timeout=30)
    else:
        from opensearchpy import OpenSearch

        from wardowl.backends.opensearch import OpenSearchBackend as Backend
        from wardowl.backends.opensearch import create_index

        client = OpenSearch(hosts=[url], timeout=30)
    client.indices.delete(index=table, ignore_unavailable=True)
    create_index(client, table, DIM)
    backend = Backend(client, table, embed)
    backend.add(world.chunks, texts)
    client.indices.refresh(index=table)
    client.indices.forcemerge(index=table, max_num_segments=1)
    return backend, f'url = "{url}"\nindex = "{table}"', {}


def token(who: Subject, key=KEY, seconds: int = 600, **changes) -> str:
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": "knowledge", "sub": who.id, "groups": sorted(who.groups), "iat": now} | {
        "tid": who.attributes["tenant"],
        "exp": now + seconds,
        **changes,
    }
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, "RS256", headers={"kid": "k1"})


ISSUER = "https://login.example.com/realms/acme"


class Command:
    """Runs `wardowl mcp` with a file, and keeps everything it writes."""

    def __init__(self, folder: Path, pem: Path, keys_port: int, embed_port: int) -> None:
        self.folder, self.pem = folder, pem
        self.oidc = (
            f'[identity]\nkind = "oidc"\nissuer = "{ISSUER}"\naudience = "knowledge"\n'
            f'jwks_url = "https://localhost:{keys_port}/keys"\n'
        )
        self.embedding = (
            f'[embedding]\nurl = "http://127.0.0.1:{embed_port}/v1/embeddings"\nmodel = "small"\n'
            'api_key = { env = "EMBED_KEY" }\n'
        )
        self.log = folder / "command.log"
        self.log.write_text("")

    def file(self, *tables: str) -> Path:
        text = "\n".join([self.embedding, *tables])
        path = self.folder / f"{hashlib.sha256(text.encode()).hexdigest()[:12]}.toml"
        path.write_text(text, encoding="utf-8")
        tomllib.loads(text)
        return path

    def environ(self, extra: dict[str, str]) -> dict[str, str]:
        keep = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
        return keep | {"EMBED_KEY": EMBED_KEY, "SSL_CERT_FILE": str(self.pem)} | extra

    def program(self, path: Path, control: str | None = None) -> list[str]:
        if control is None:
            return [shutil.which("wardowl") or "wardowl", "mcp", "--config", str(path)]
        code = f"{CONTROLS[control]}\nfrom wardowl.cli import main\nraise SystemExit(main())"
        return [sys.executable, "-c", code, "mcp", "--config", str(path)]


# Faults planted in the running command, to show that the comparison would notice them.
CONTROLS = {
    "the first caller's identity is kept": (
        "import wardowl._mcp_serve as s\n_was, kept = s._subject, []\n"
        "s._subject = lambda t: (kept or kept.append(_was(t)) or kept)[0]"
    ),
    "groups are read from nobody": (
        "import wardowl._mcp_serve as s\nfrom wardowl import Subject\n_was = s._subject\n"
        "s._subject = lambda t: Subject(_was(t).id, (), _was(t).attributes)"
    ),
    "the tenant is not applied": "import wardowl.cli as c\nc.AllOf = lambda tenant, rest: rest",
}


def rows(answer) -> tuple | None:
    if answer.is_error:
        return None
    body = answer.structured_content
    return tuple((h["id"], h["text"], h["score"]) for h in body["results"]), body["complete"]


async def ask(client: Client, question: str):
    return rows(await client.call_tool("search", {"query": question, "limit": K}))


async def over_stdio(command: Command, path: Path, extra: dict, questions: list[str]) -> list:
    program = command.program(path)
    server = StdioServerParameters(command=program[0], args=program[1:], env=command.environ(extra))
    with open(command.log, "a") as log:
        async with Client(stdio_client(server, errlog=log)) as client:
            return [await ask(client, q) for q in questions]


async def over_http(port: int, cases: list[tuple[str, str]]) -> list:
    """Each case is a token and a question; eight at a time, each with a connection of its own."""
    gate = asyncio.Semaphore(8)

    async def one(bearer: str, question: str):
        headers = {"Authorization": f"Bearer {bearer}", "Host": "knowledge.example.com"}
        address = f"http://127.0.0.1:{port}/mcp"
        async with (
            gate,
            httpx2.AsyncClient(headers=headers, timeout=60) as web,
            Client(streamable_http_client(address, http_client=web)) as client,
        ):
            return await ask(client, question)

    return await asyncio.gather(*(one(*case) for case in cases))


def status(port: int, bearer: str | None, host: str = "knowledge.example.com") -> int:
    call = {"name": "search", "arguments": {"query": f"{MARK} refused"}}
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Host": host}
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    web = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    web.request(
        "POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}), headers
    )
    answer = web.getresponse()
    answer.read()  # the status comes before the search: wait until all of it is done
    return answer.status


class Serving:
    """The command over HTTP, for the time of a `with`."""

    def __init__(self, command: Command, port: int, tables: list[str], extra: dict, control: str | None = None) -> None:
        server = f'[server]\ntransport = "http"\nport = {port}\npublic_url = "https://knowledge.example.com/mcp"\n'
        self.command, self.port, self.extra = command, port, extra
        self.program = command.program(command.file(*tables, server), control)

    def __enter__(self) -> int:
        log = open(self.command.log, "a")
        self.process = subprocess.Popen(
            self.program, env=self.command.environ(self.extra), stdout=log, stderr=log, stdin=subprocess.DEVNULL
        )
        for _ in range(300):
            try:
                status(self.port, None)
                return self.port
            except OSError:
                if self.process.poll() is not None:
                    raise SystemExit(f"the command ended: {self.command.log.read_text()[-2000:]}") from None
                time.sleep(0.2)
        raise SystemExit("the command does not listen")

    def __exit__(self, *_: object) -> None:
        self.process.terminate()
        self.process.wait(20)


def expected(retriever: PermissionedRetriever, who: Subject, question: str) -> tuple:
    result = retriever.retrieve(question, who, K)
    return tuple((h.id, h.text, h.score) for h in result.hits), result.complete


def compare(world: World, name: str, cases: list[tuple[Subject, str]], got: list, retriever, tenant: bool) -> dict:
    """Differences from the library in chunks, texts, order or `complete`, and hits the oracle forbids."""
    out = {
        "cases": len(cases),
        "hits": 0,
        "differences": 0,
        "scores_apart": 0.0,
        "leaks": 0,
        "failed": 0,
        "forbidden_nearer": 0,
    }
    for (who, question), answer in zip(cases, got, strict=True):
        if answer is None:
            out["failed"] += 1
            continue
        out["hits"] += len(answer[0])
        library = expected(retriever, who, question)
        same = [h[:2] for h in answer[0]] == [h[:2] for h in library[0]] and answer[1] == library[1]
        apart = max((abs(a[2] - b[2]) for a, b in zip(answer[0], library[0], strict=False)), default=0.0)
        if same:
            out["scores_apart"] = max(out["scores_apart"], apart)
        if not same or apart > SCORE:
            out["differences"] += 1
            if out["differences"] <= 3:
                out.setdefault("examples", []).append({"question": question, "command": answer, "library": library})
        out["leaks"] += sum(not world.permitted(who, h[0], tenant) for h in answer[0])
        near = retriever.backend.search(question, K)
        out["forbidden_nearer"] += any(not world.permitted(who, h.id, tenant) for h in near)
    print(name, out, flush=True)
    return out


def refusals(command: Command, port: int, tables: list[str], extra: dict, who: Subject) -> dict:
    """Requests and files that must be refused before anything is searched."""
    bad = {
        "no token": None,
        "not a token": "abc",
        "expired": token(who, seconds=-60),
        "another issuer": token(who, iss="https://evil.example.com"),
        "another audience": token(who, aud="payroll"),
        "another key": token(who, key=OTHER),
        "no person": token(who, sub=None),
        "no tenant": token(who, tid=None),
    }
    before = Endpoint.asked
    with Serving(command, port, tables, extra):
        codes = {name: status(port, bearer) for name, bearer in bad.items()}
        codes["another host"] = status(port, token(who), "evil.example.com")
        good = status(port, token(who))
    permissions, identity, kind = tables
    http_table = '[server]\ntransport = "http"\npublic_url = "https://knowledge.example.com/mcp"\n'
    fixed = '[identity]\nkind = "fixed"\nuser = "ann"\ntenant = "acme"\n'
    files = {
        "permissions left out": [identity, kind, http_table],
        "permissions off": ['[permissions]\nkind = "off"\n', identity, kind, http_table],
        "a misspelt setting": [permissions + "tennant = true\n", identity, kind, http_table],
        "no identity": [permissions, kind, http_table],
        "fixed over http": [permissions, fixed, kind, http_table],
        "a token where http has none": [permissions, identity + 'token = { env = "T" }\n', kind, http_table],
        "a secret in the file": [permissions, identity + f'token = "{token(who)}"\n', kind],
        "a variable that is not set": [permissions, identity + 'token = { env = "ABSENT" }\n', kind],
        "a token that is refused": [permissions, identity + 'token = { env = "BAD" }\n', kind],
    }
    exits = {}
    for name, parts in files.items():
        run = subprocess.run(
            command.program(command.file(*parts)),
            env=command.environ(extra | {"BAD": bad["another key"]}),
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
            text=True,
        )
        exits[name] = [run.returncode, run.stderr.strip().splitlines()[-1]]
        with open(command.log, "a") as log:
            log.write(run.stdout + run.stderr)
    return {"good": good, "codes": codes, "exits": exits, "questions_embedded": Endpoint.asked - before - 1}


def spoken(command: Command, extra: dict) -> list[str]:
    """What may not be in anything the command wrote: secrets, tokens, questions, groups."""
    text = command.log.read_text(errors="replace")
    secrets = [EMBED_KEY, FGA_KEY, MARK, "eyJ", *(g for g in GROUPS if len(g) > 4), *extra.values()]
    return sorted({s for s in secrets if s in text})


def openfga(world: World):
    os.environ.setdefault("WARDOWL_TEST_DATABASE_URL", DSN)  # soak.py, which services.py builds on, asks for it
    from services import OpenFGA, start

    start("openfga")
    for _ in range(100):
        try:
            fga = OpenFGA()
            break
        except OSError:
            time.sleep(0.3)
    people = [u for u in USERS if u.startswith("user-")]
    teams = {g: world.rng.sample(people, 8) for g in GROUPS if g.startswith("team-")}
    facts = [(u, "member", f"group:{g}") for g, members in teams.items() for u in members]
    for c in world.chunks:
        facts += [
            (g, "viewer", f"document:{c.metadata['doc_id']}")
            for g in c.metadata.get("allowed_groups", ())
            if g in teams
        ]
    for i in range(0, len(facts), 90):
        fga.write(facts[i : i + 90])
    table = f'[permissions]\nkind = "openfga"\nurl = "{FGA}"\nstore_id = "{fga.store}"\nmodel_id = "{fga.model}"\n'
    table += "contextual_groups = false\n"
    return teams, people, table, fga.authorizer()


def measure(name: str, seed: int, folder: Path, command: Command, port: int) -> dict:
    world = World(seed)
    backend, settings, extra = store(name, folder, world)
    kind = f'[store]\nkind = "{name}"\n{settings}\n'
    chunks = '[permissions]\nkind = "chunks"\n'
    both = chunks + "tenant = true\n"
    plain = PermissionedRetriever(backend, MetadataACLAuthorizer())
    apart = PermissionedRetriever(backend, AllOf(TenantAuthorizer(), MetadataACLAuthorizer()))
    identity = command.oidc + 'tenant_claim = "tid"\n'
    out: dict = {"store": name}

    cases = [(world.reader(), world.question()) for _ in range(300)]
    with Serving(command, port, [both, identity, kind], extra):
        got = asyncio.run(over_http(port, [(token(who), q) for who, q in cases]))
    out["http"] = compare(world, f"{name} http", cases, got, apart, True)

    async def people(make, count: int) -> tuple[list, list]:
        cases, runs = [], []
        for _ in range(count):
            who = world.reader()
            questions = [world.question() for _ in range(10)]
            cases += [(who, q) for q in questions]
            runs.append(over_stdio(command, *make(who), questions))
        got = []
        for i in range(0, len(runs), 4):
            got += [a for answers in await asyncio.gather(*runs[i : i + 4]) for a in answers]
        return cases, got

    def signed(who: Subject):
        return command.file(both, identity + 'token = { env = "TOKEN" }\n', kind), extra | {"TOKEN": token(who)}

    def fixed(who: Subject):
        person = f'[identity]\nkind = "fixed"\nuser = {json.dumps(who.id)}\ngroups = {json.dumps(sorted(who.groups))}\n'
        return command.file(chunks, person, kind), extra

    cases, got = asyncio.run(people(signed, 12))
    out["stdio, token"] = compare(world, f"{name} stdio, token", cases, got, apart, True)
    cases, got = asyncio.run(people(fixed, 12))
    out["stdio, fixed"] = compare(world, f"{name} stdio, fixed", cases, got, plain, False)
    out["refusals"] = refusals(command, port, [both, identity, kind], extra, world.reader())

    if name == "pgvector":
        out["controls"] = {}
        for control in CONTROLS:
            cases = [(world.reader(), world.question()) for _ in range(100)]
            with Serving(command, port, [both, identity, kind], extra, control):
                got = asyncio.run(over_http(port, [(token(who), q) for who, q in cases]))
            out["controls"][control] = compare(world, control, cases, got, apart, True)
        out["openfga"] = with_openfga(world, backend, command, port, kind, extra)
        out["expiry"] = asyncio.run(expiry(world, command, [both, identity, kind], extra))
    out["said"] = spoken(command, extra)
    return out


def with_openfga(world: World, backend, command: Command, port: int, kind: str, extra: dict) -> dict:
    teams, people, table, authorizer = openfga(world)
    retriever = PermissionedRetriever(backend, authorizer)
    cases = [(Subject(world.rng.choice(people), (), {"tenant": "acme"}), world.question()) for _ in range(200)]
    with Serving(command, port, [table, command.oidc, kind], extra):
        got = asyncio.run(over_http(port, [(token(who), q) for who, q in cases]))
    # The oracle knows a reader by the teams they are in; direct grants are not written to OpenFGA.
    real = [(Subject("nobody", [g for g, m in teams.items() if who.id in m], who.attributes), q) for who, q in cases]
    out = compare(world, "pgvector openfga", cases, got, retriever, False) | {"leaks": 0}
    for (who, _), answer in zip(real, got, strict=True):
        groups = lambda h: set(world.by_id[h[0]].metadata.get("allowed_groups", ()))  # noqa: E731
        out["leaks"] += sum(not groups(h) & who.groups for h in (answer or ((),))[0])
    return out


async def expiry(world: World, command: Command, tables: list[str], extra: dict) -> dict:
    """One program that runs on after its token has expired."""
    permissions, identity, kind = tables
    path = command.file(permissions, identity + 'token = { env = "TOKEN" }\n', kind)
    program = command.program(path)
    environ = command.environ(extra | {"TOKEN": token(world.reader(), seconds=20)})
    with open(command.log, "a") as log:
        server = StdioServerParameters(command=program[0], args=program[1:], env=environ)
        async with Client(stdio_client(server, errlog=log)) as client:
            first = await ask(client, world.question())
            await asyncio.sleep(21)
            before = Endpoint.asked
            later = [await ask(client, world.question()) for _ in range(3)]
            return {
                "answered_before": first is not None,
                "answered_after": sum(a is not None for a in later),
                "questions_embedded_after": Endpoint.asked - before,
            }


def passed(result: dict) -> bool:
    runs = [result[k] for k in ("http", "stdio, token", "stdio, fixed", "openfga") if k in result]
    good = all(r["differences"] == r["leaks"] == r["failed"] == 0 and r["forbidden_nearer"] for r in runs)
    refused = result["refusals"]
    codes = dict(refused["codes"])
    good &= refused["good"] == 200 and codes.pop("another host") == 421 and set(codes.values()) == {401}
    good &= all(code == 2 for code, _ in refused["exits"].values()) and refused["questions_embedded"] == 0
    good &= not result["said"]
    if "controls" in result:
        good &= all(c["differences"] > 0 for c in result["controls"].values())
        good &= result["expiry"] == {"answered_before": True, "answered_after": 0, "questions_embedded_after": 0}
    return bool(good)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("store", choices=["pgvector", "chroma", *PORTS])
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--port", type=int, default=8100)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    folder = Path(tempfile.mkdtemp())
    pem = certificate(folder)
    command = Command(folder, pem, listen(pem), listen())
    started = time.time()
    result = measure(args.store, args.seed, folder, command, args.port)
    result |= {"seed": args.seed, "seconds": round(time.time() - started), "passed": passed(result)}
    print(json.dumps(result, indent=1, ensure_ascii=False))
    if args.out:
        args.out.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        shutil.copy(command.log, args.out.with_suffix(".log"))
    raise SystemExit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
