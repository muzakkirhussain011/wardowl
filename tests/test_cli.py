"""The `wardowl` command: what a configuration file serves, and everything it refuses to serve."""

from __future__ import annotations

import asyncio
import json
import re
import socket
import threading
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("mcp.server.mcpserver")

from mcp import Client
from mcp.server.auth.provider import AccessToken

import wardowl
from wardowl import AuthorizationError, Document, InMemoryBackend, Subject, cli
from wardowl._config import ConfigError
from wardowl._mcp_serve import _subject, make_server, serve

jwt = pytest.importorskip("jwt")
rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
pytest.importorskip("fastapi")

SECRET = "s3cr3t-value"  # noqa: S105
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ISSUER, AUDIENCE = "https://login.example.com", "knowledge"

DOCUMENTS = [
    Document("handbook", "leave is 25 days", {"allowed_groups": ["*"], "tenant": "acme", "title": "Handbook"}),
    Document("salaries", "salary bands", {"allowed_groups": ["hr"], "tenant": "acme", "title": "Salaries"}),
    Document("other", "leave at the other company", {"allowed_groups": ["*"], "tenant": "other", "title": "Other"}),
]


class _Service(BaseHTTPRequestHandler):
    """An embedding endpoint."""

    answer: object = {"data": [{"embedding": [1.0, 0.0]}]}
    seen: list = []  # noqa: RUF012

    def _send(self, body):
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.path, body, self.headers.get("Authorization")))
        self._send(type(self).answer)

    def log_message(self, *args):
        pass


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(_Service, "answer", {"data": [{"embedding": [1.0, 0.0]}]})
    monkeypatch.setattr(_Service, "seen", [])
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def published(monkeypatch):
    """The keys the identity provider publishes: a test may take them away, or the whole provider."""
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
    keys = {ISSUER + "/keys": [public | {"kid": "k1", "alg": "RS256", "use": "sig"}]}

    def fetch(client):
        if client.uri not in keys:
            raise jwt.PyJWKClientConnectionError("no answer")
        return {"keys": keys[client.uri]}

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", fetch)
    return keys


class _Store(InMemoryBackend):
    """Embeds the question as a real store's backend does, then searches the documents in memory."""

    def __init__(self, embed):
        super().__init__(DOCUMENTS)
        self.embed = embed

    def search(self, query, k, filter=None):
        self.embed(query if isinstance(query, str) else query.text)
        return super().search(query, k, filter)


@pytest.fixture(autouse=True)
def store(monkeypatch):
    opened = []

    def qdrant(table, embed, timeout):
        table.url("url")
        table.secret("api_key", None)
        table.text("collection")
        table.finish()
        opened.append(True)
        return _Store(embed)

    monkeypatch.setitem(cli._STORES, "qdrant", qdrant)
    return opened


def config(service, **changes):
    """A file that works, with tables replaced. None leaves a table out."""
    tables = {
        "store": 'kind = "qdrant"\nurl = "http://localhost:6333"\ncollection = "docs"',
        "embedding": f'url = "{service}/v1/embeddings"\nmodel = "small"\napi_key = {{ env = "EMBED_KEY" }}',
        "permissions": 'kind = "chunks"',
        "identity": 'kind = "fixed"\nuser = "ann"\ngroups = ["hr"]',
    } | changes
    return "\n".join(f"[{name}]\n{body}" for name, body in tables.items() if body is not None)


def oidc(extra=""):
    return f'kind = "oidc"\nissuer = "{ISSUER}"\naudience = "{AUDIENCE}"\njwks_url = "{ISSUER}/keys"\n{extra}'


def token(key=KEY, **changes):
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": "bob", "groups": ["eng"], "iat": now, "exp": now + 60} | changes
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, "RS256", headers={"kid": "k1"})


ENVIRON = {"EMBED_KEY": SECRET}
HTTP = 'transport = "http"\npublic_url = "https://knowledge.example.com/mcp"'
QDRANT = cli._STORES["qdrant"]


def found(server, query="leave salary"):
    async def ask():
        async with Client(server) as client:
            return await client.call_tool("search", {"query": query, "limit": 10})

    return asyncio.run(ask()).structured_content


def ids(answer):
    return {hit["id"] for hit in answer["results"]}


# ---- what it serves --------------------------------------------------------------------------------


def test_a_file_serves_one_persons_search(service):
    served = cli.build(config(service), ENVIRON)
    assert ids(found(make_server(served))) == {"handbook", "salaries", "other"}
    path, body, key = _Service.seen[-1]
    assert (path, body["model"], body["input"], key) == (
        "/v1/embeddings",
        "small",
        "leave salary",
        f"Bearer {SECRET}",
    )
    nobody = cli.build(config(service, identity='kind = "fixed"\nuser = "bob"'), ENVIRON)
    assert ids(found(make_server(nobody))) == {"handbook", "other"}


def test_a_tenant_is_kept_apart(service):
    identity = 'kind = "fixed"\nuser = "ann"\ngroups = ["hr"]\ntenant = "acme"'
    served = cli.build(config(service, permissions='kind = "chunks"\ntenant = true', identity=identity), ENVIRON)
    assert ids(found(make_server(served))) == {"handbook", "salaries"}


def test_the_server_table_names_the_tool_and_shows_only_the_metadata_it_lists(service):
    server = 'name = "Knowledge"\nlimit = 2\nmax_limit = 30\nmetadata = ["title"]\ndescription = "Ask HR"\ntimeout = 3'
    served = cli.build(config(service, server=server), ENVIRON)
    assert served.name == "Knowledge"
    assert served.tool["limit"] == 2
    hits = found(make_server(served))["results"]
    assert {tuple(hit["metadata"]) for hit in hits} == {("title",)}


def test_a_signed_token_chooses_the_person_over_stdio(service):
    environ = ENVIRON | {"TOKEN": token(sub="ann", groups=["hr"], tid="acme")}
    served = cli.build(
        config(
            service,
            permissions='kind = "chunks"\ntenant = true',
            identity=oidc('token = { env = "TOKEN" }\ntenant_claim = "tid"'),
        ),
        environ,
    )
    assert served.identity.subject == Subject("ann", ["hr"], {"tenant": "acme"})
    assert "the user of one token" in served.summary
    assert ids(found(make_server(served))) == {"handbook", "salaries"}


def test_over_stdio_a_token_that_runs_out_ends_the_access(service, published, caplog):
    environ = ENVIRON | {"TOKEN": token(sub="ann", groups=["hr"])}
    served = cli.build(config(service, identity=oidc('token = { env = "TOKEN" }')), environ)
    server = make_server(served)
    assert "salaries" in ids(found(server))
    _Service.seen.clear()
    for key in published[ISSUER + "/keys"]:
        key["kid"] = "k2"  # the provider withdrew the one that signed the token
    served.identity.verify._clock = lambda: time.monotonic() + 3600
    assert found(server) is None
    assert _Service.seen == []
    assert "token is no longer accepted" in caplog.text
    assert environ["TOKEN"] not in caplog.text
    published.clear()
    served.identity.verify._clock = lambda: time.monotonic() + 7200
    assert found(server) is None
    assert "could not fetch the identity provider's keys" in caplog.text
    assert _Service.seen == []


def test_a_token_that_expires_while_the_server_runs_searches_nothing(service):
    environ = ENVIRON | {"TOKEN": token(exp=int(time.time()) + 2)}
    server = make_server(cli.build(config(service, identity=oidc('token = { env = "TOKEN" }')), environ))
    assert ids(found(server)) == {"handbook", "other"}
    time.sleep(3)
    assert found(server) is None


def test_openfga_is_built_as_the_file_says(service):
    permissions = (
        'kind = "openfga"\nurl = "http://localhost:8080"\nstore_id = "01"\ntoken = { env = "FGA" }\nmodel_id = "02"\n'
        'object_type = "file"\nuser_type = "person"\nresource_field = "file_id"\nrelation = "can_read"\n'
        'contextual_groups = false\nconsistency = "HIGHER_CONSISTENCY"'
    )
    served = cli.build(config(service, permissions=permissions), ENVIRON | {"FGA": SECRET})
    authorizer = served.retriever.authorizer
    assert type(authorizer).__name__ == "OpenFGAAuthorizer"
    assert authorizer.base == "http://localhost:8080/stores/01"
    expected = {
        "model_id": "02",
        "object_type": "file",
        "user_type": "person",
        "resource_field": "file_id",
        "relations": {"read": "can_read"},
        "contextual_groups": False,
        "consistency": "HIGHER_CONSISTENCY",
    }
    assert {name: getattr(authorizer, name) for name in expected} == expected
    with pytest.raises(ConfigError, match=r"\[permissions\] consistency: .*must be one of"):
        cli.build(config(service, permissions=permissions.replace("HIGHER", "SOME")), ENVIRON | {"FGA": SECRET})


def test_the_fields_and_claims_the_file_names_are_the_ones_read(service):
    environ = ENVIRON | {"TOKEN": token(sub="title-reader", groups=None, roles=["Salaries"])}
    permissions = 'kind = "chunks"\nusers_field = "nobody"\ngroups_field = "title"'
    with pytest.raises(ConfigError, match=r"token: was refused \(MissingRequiredClaimError \(groups\)\)"):
        identity = oidc('token = { env = "TOKEN" }\nrequire_groups = true')
        cli.build(config(service, identity=identity), environ)
    identity = oidc('token = { env = "TOKEN" }\nrequire_groups = true\ngroups_claim = "roles"')
    served = cli.build(config(service, permissions=permissions, identity=identity), environ)
    assert served.identity.subject == Subject("title-reader", ["Salaries"])
    authorizer = served.retriever.authorizer
    assert (authorizer.users_field, authorizer.groups_field) == ("nobody", "title")


def test_a_clock_that_is_a_little_behind_is_allowed_for_when_the_file_says_so(service):
    environ = ENVIRON | {"TOKEN": token(exp=int(time.time()) - 5)}
    with pytest.raises(ConfigError, match="ExpiredSignatureError"):
        cli.build(config(service, identity=oidc('token = { env = "TOKEN" }')), environ)
    served = cli.build(config(service, identity=oidc('token = { env = "TOKEN" }\nleeway = 60')), environ)
    assert served.identity.subject == Subject("bob", ["eng"])


@pytest.mark.parametrize(
    ("kind", "settings", "client", "expected"),
    [
        (
            "qdrant",
            'url = "https://q.example.com"\napi_key = { env = "EMBED_KEY" }\ncollection = "docs"',
            "QdrantClient",
            {"url": "https://q.example.com", "api_key": SECRET, "timeout": 10},
        ),
        ("pgvector", 'dsn = { env = "EMBED_KEY" }\ntable = "docs"', "ConnectionPool", {"timeout": 10.0, "max_size": 4}),
        (
            "elasticsearch",
            'url = "http://search:9200"\nallow_insecure = true\nindex = "docs"',
            "Elasticsearch",
            {"api_key": None, "request_timeout": 10.0},
        ),
        (
            "opensearch",
            'url = "https://search:9200"\nuser = "ann"\npassword = { env = "EMBED_KEY" }\nindex = "docs"',
            "OpenSearch",
            {"hosts": ["https://search:9200"], "http_auth": ("ann", SECRET), "timeout": 10.0},
        ),
    ],
)
def test_each_stores_client_is_opened_as_the_file_says(service, monkeypatch, kind, settings, client, expected):
    pytest.importorskip(f"wardowl.backends.{kind}")
    opened = []

    def connect(*args, **options):
        opened.append(options)
        return MagicMock()

    monkeypatch.setattr(cli, "_load", lambda module, extra: SimpleNamespace(**{client: connect}))
    monkeypatch.setitem(cli._STORES, "qdrant", QDRANT)
    backend = cli.build(config(service, store=f'kind = "{kind}"\n{settings}'), ENVIRON).retriever.backend
    assert type(backend).__name__.lower() == f"{kind}backend"
    assert {name: opened[0].get(name) for name in expected} == expected


def test_a_chroma_folder_is_searched_and_never_created(service, tmp_path, run):
    chromadb = pytest.importorskip("chromadb")
    missing = tmp_path / "none"
    store = f'kind = "chroma"\npath = {json.dumps(str(missing))}\ncollection = "docs"'
    with pytest.raises(ConfigError, match=r"\[store\] path: is not a folder"):
        cli.build(config(service, store=store), ENVIRON)
    assert not missing.exists()
    folder = tmp_path / "chroma"
    client = chromadb.PersistentClient(path=str(folder))
    store = f'kind = "chroma"\npath = {json.dumps(str(folder))}\ncollection = "docs"'
    code, err = run(config(service, store=store))
    assert code == 2
    assert "[store] could not be opened (NotFoundError)" in err
    collection = client.create_collection("docs", embedding_function=None)
    ChromaBackend = pytest.importorskip("wardowl.backends.chroma").ChromaBackend
    ChromaBackend(collection).add(DOCUMENTS, [[1.0, 0.0]] * 3)
    served = cli.build(config(service, store=store), ENVIRON)
    assert ids(found(make_server(served))) == {"handbook", "salaries", "other"}


# ---- over HTTP ---------------------------------------------------------------------------------------


def listening(service, extra=""):
    """Serve over HTTP on a free port of this machine, which is returned."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    server = f'transport = "http"\nport = {port}\npublic_url = "http://localhost:{port}/mcp"'
    served = cli.build(config(service, identity=oidc(extra), server=server), ENVIRON)
    assert "the user of each request's token" in served.summary
    threading.Thread(target=serve, args=(make_server(served), served), daemon=True).start()
    for _ in range(100):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.05)
    return port


@pytest.fixture
def over_http(service):
    port = listening(service)

    def ask(bearer, host=None):
        call = {"name": "search", "arguments": {"query": "leave salary", "limit": 10}}
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}).encode(),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Host": host or f"localhost:{port}",
                **({} if bearer is None else {"Authorization": f"Bearer {bearer}"}),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
                text = response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code
        data = [line[6:] for line in text.splitlines() if line.startswith("data: {")] or [text]
        return ids(json.loads(data[-1])["result"]["structuredContent"])

    return ask


def test_each_request_over_http_is_answered_for_the_person_its_token_names(service, over_http):
    assert over_http(token()) == {"handbook", "other"}
    assert over_http(token(sub="ann", groups=["hr"])) == {"handbook", "salaries", "other"}
    assert over_http(token()) == {"handbook", "other"}


def test_requests_over_http_without_a_good_token_search_nothing(service, over_http):
    past = int(time.time()) - 600
    bad = {
        "none": None,
        "not a token": "abc",
        "expired": token(exp=past),
        "another issuer": token(iss="https://evil.example.com"),
        "another audience": token(aud="payroll"),
        "another key": token(key=OTHER_KEY),
        "no person": token(sub=None),
        "groups that are no list": token(groups="hr"),
    }
    assert {name: over_http(value) for name, value in bad.items()} == dict.fromkeys(bad, 401)
    assert _Service.seen == []


@pytest.mark.parametrize(
    ("extra", "scopes"), [("", ["openid"]), ('scopes = ["knowledge", "api://7f/read"]', ["knowledge", "api://7f/read"])]
)
def test_a_client_is_told_where_to_sign_in_and_what_to_ask_for(service, extra, scopes):
    port = listening(service, extra)
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(f"http://localhost:{port}/mcp", data=b"{}", timeout=20)
    assert refused.value.code == 401
    challenge = refused.value.headers["WWW-Authenticate"]
    with urllib.request.urlopen(re.search(r'resource_metadata="([^"]+)"', challenge)[1], timeout=20) as answer:  # noqa: S310
        told = json.load(answer)
    assert told["resource"] == f"http://localhost:{port}/mcp"
    assert told["authorization_servers"] == [ISSUER]
    assert told["scopes_supported"] == scopes
    assert re.findall(r'scope="([^"]*)"', challenge) == [" ".join(scopes)]


def test_while_the_provider_gives_no_keys_nobody_is_let_in(service, published):
    served = cli.build(config(service, identity=oidc(), server=HTTP), ENVIRON)
    published.clear()
    served.identity.verify._clock = lambda: time.monotonic() + 3600
    verifier = make_server(served)._token_verifier
    with pytest.raises(AuthorizationError):
        asyncio.run(verifier.verify_token(token()))


def test_a_server_for_several_people_is_never_made_without_a_check_of_their_tokens(service):
    served = cli.build(config(service, identity=oidc(), server=HTTP), ENVIRON)
    with pytest.raises(ValueError, match="needs a check of their tokens"):
        make_server(replace(served, identity=cli.Identity(Subject("ann", ["hr"]))))
    for unchecked in (AccessToken(token="t", client_id="c", scopes=[]),):  # noqa: S106
        with pytest.raises(ValueError, match="was not checked by this server"):
            _subject(unchecked)


def test_a_request_for_another_host_is_refused(service, over_http):
    assert over_http(token(), host="evil.example.com") == 421
    assert _Service.seen == []


# ---- what it refuses -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"permissions": None}, r"\[permissions\] is missing"),
        ({"permissions": ""}, r"\[permissions\] kind: is missing"),
        ({"permissions": 'kind = "off"'}, r"\[permissions\] kind: is not one of chunks, openfga"),
        ({"permissions": 'kind = "chunks"\nuser_field = "u"'}, r"user_field: is not a setting here"),
        ({"permissions": 'kind = "chunks"\ntenant = true'}, r"\[identity\] tenant: is missing"),
        ({"identity": None}, r"\[identity\] is missing"),
        ({"identity": 'kind = "fixed"'}, r"\[identity\] user: is missing"),
        ({"server": HTTP}, r"\[identity\] kind: fixed gives everyone who connects one person's access"),
        ({"server": 'transport = "http"'}, r"\[server\] public_url: is missing"),
        ({"server": 'transport = "http"\npublic_url = "http://k.example.com/mcp"'}, "public_url: must use https$"),
        ({"server": "limit = 5\nmax_limit = 2"}, "max_limit: must be a whole number of at least 5"),
        ({"server": 'hots = "0.0.0.0"'}, "hots: is not a setting here"),
        ({"server": HTTP, "identity": oidc('scopes = ["a b"]')}, r"\[identity\] scopes: holds a name with a space"),
        ({"server": HTTP, "identity": oidc("""scopes = ['a"b']""")}, r"\[identity\] scopes: holds a name with a space"),
        ({"identity": oidc('token = { env = "EMBED_KEY" }\nscopes = ["a"]')}, "scopes: is not a setting here"),
        ({"store": None}, r"\[store\] is missing"),
        ({"store": 'kind = "redis"'}, r"\[store\] kind: is not one of chroma"),
        ({"embedding": None}, r"\[embedding\] is missing"),
        ({"embedding": 'model = "small"'}, r"\[embedding\] url: is missing"),
        ({"idenity": 'kind = "fixed"'}, r"\[idenity\] is not a table of this file. Did you mean identity\?"),
    ],
)
def test_a_file_that_leaves_something_open_is_refused_before_a_store_is_opened(service, store, changes, message):
    with pytest.raises(ConfigError, match=message):
        cli.build(config(service, **changes), ENVIRON)
    assert store == []


@pytest.mark.parametrize("missing", ["issuer", "audience", "jwks_url"])
def test_oidc_needs_all_of_its_settings(service, missing):
    identity = "\n".join(line for line in oidc().splitlines() if not line.startswith(missing))
    with pytest.raises(ConfigError, match=rf"\[identity\] {missing}: is missing"):
        cli.build(config(service, identity=identity, server=HTTP), ENVIRON)


def test_a_key_for_this_machine_is_not_sent_through_a_proxy_over_plain_http(service, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://proxy.example.com:3128")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    with pytest.raises(ConfigError, match=r"\[embedding\] url: .*unencrypted"):
        cli.build(config(service), ENVIRON)
    permissions = 'kind = "openfga"\nurl = "http://localhost:8080"\nstore_id = "01"\ntoken = { env = "EMBED_KEY" }'
    with pytest.raises(ConfigError, match=r"\[permissions\] url: .*unencrypted"):
        cli.build(config(service, permissions=permissions), ENVIRON)


def test_a_user_name_for_the_store_needs_its_password(service, monkeypatch):
    monkeypatch.setitem(cli._STORES, "opensearch", cli._opensearch)
    store = 'kind = "opensearch"\nurl = "https://search:9200"\nuser = "ann"\nindex = "docs"'
    with pytest.raises(ConfigError, match=r"\[store\] user: and password go together"):
        cli.build(config(service, store=store), ENVIRON)


def test_a_key_is_not_sent_over_plain_http(service):
    embedding = 'url = "http://models.example.com/v1/embeddings"\nmodel = "small"\napi_key = { env = "EMBED_KEY" }'
    with pytest.raises(ConfigError, match=r"\[embedding\] url: .*https"):
        cli.build(config(service, embedding=embedding), ENVIRON)


def test_the_providers_keys_are_fetched_over_https_only_and_before_anything_else(service, store, published):
    plain = oidc().replace(f"{ISSUER}/keys", "http://localhost:8080/keys")
    with pytest.raises(ConfigError, match=r"\[identity\] jwks_url: must use https"):
        cli.build(config(service, identity=plain, server=HTTP), ENVIRON)
    published.clear()
    for server, extra in ((HTTP, ""), (None, 'token = { env = "TOKEN" }')):
        with pytest.raises(ConfigError, match=r"\[identity\] jwks_url: gave no keys"):
            cli.build(config(service, identity=oidc(extra), server=server), ENVIRON | {"TOKEN": token()})
    assert store == []


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"aud": "payroll"}, "InvalidAudienceError"),
        ({"exp": 1}, "ExpiredSignatureError"),
        ({"key": OTHER_KEY}, "InvalidSignatureError"),
        ({"sub": ""}, "the token's sub claim is not a user id"),
    ],
)
def test_a_refused_token_stops_the_start_and_is_not_repeated(service, changes, reason):
    bad = token(**changes)
    with pytest.raises(ConfigError, match=rf"\[identity\] token: was refused \({reason}\)") as caught:
        cli.build(config(service, identity=oidc('token = { env = "TOKEN" }')), ENVIRON | {"TOKEN": bad})
    assert bad not in str(caught.value)


# ---- the command itself ----------------------------------------------------------------------------------


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("EMBED_KEY", SECRET)

    def run(text, *options):
        path = tmp_path / "wardowl.toml"
        path.write_text(text, encoding="utf-8")
        code = cli.main(["mcp", "--config", str(path), *options])
        out, err = capsys.readouterr()
        assert SECRET not in out + err
        assert out == ""  # over stdio it belongs to the protocol
        return code, err

    return run


def test_check_searches_once_and_says_what_would_be_served(service, run):
    code, err = run(config(service), "--check")
    assert (code, len(_Service.seen)) == (0, 1)
    assert "store: qdrant; permissions: MetadataACLAuthorizer; identity: one fixed user; transport: stdio" in err


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"data": []},
        {"data": [{"embedding": ["x"]}]},
        {"data": [{"embedding": []}]},
        {"data": [{"embedding": [float("nan"), 1.0]}]},
        [],
        None,
    ],
)
def test_check_fails_when_the_embedding_does_not_work(service, run, monkeypatch, answer):
    monkeypatch.setattr(_Service, "answer", answer)
    code, err = run(config(service), "--check")
    assert code == 2
    assert "a trial search failed" in err
    assert "[embedding]" in err


def test_check_fails_when_the_embedding_service_does_not_answer(service, run):
    embedding = 'url = "http://127.0.0.1:9/v1/embeddings"\nmodel = "small"'
    code, err = run(config(service, embedding=embedding), "--check")
    assert code == 2
    assert "look at [store] or [embedding]" in err


def test_check_fails_when_the_permission_service_does_not_answer(service, run):
    permissions = 'kind = "openfga"\nurl = "http://127.0.0.1:9"\nstore_id = "01"'
    code, err = run(config(service, permissions=permissions), "--check")
    assert code == 2
    assert "look at [permissions]" in err


def test_a_store_that_cannot_be_opened_is_named_without_its_message(service, run, monkeypatch):
    def broken(table, embed, timeout):
        raise OSError(f"cannot reach db with password {SECRET}")

    monkeypatch.setitem(cli._STORES, "qdrant", broken)
    code, err = run(config(service))
    assert code == 2
    assert "[store] could not be opened (OSError)" in err


def test_an_address_the_server_cannot_publish_is_refused(service, run):
    server = 'transport = "http"\npublic_url = "https://know ledge.example.com/mcp"'
    code, err = run(config(service, identity=oidc(), server=server), "--check")
    assert code == 2
    assert "is not a complete web address" in err


def test_an_sdk_that_cannot_tell_clients_what_to_ask_for_is_refused(service, run, monkeypatch):
    older = SimpleNamespace(model_fields={"required_scopes": None})  # as in mcp 2.3
    monkeypatch.setattr("wardowl._mcp_serve.AuthSettings", older)
    code, err = run(config(service, identity=oidc(), server=HTTP))
    assert code == 2
    assert 'pip install "mcp>=2.4"' in err
    assert run(config(service), "--check")[0] == 0  # over stdio nobody signs in


def test_a_file_it_cannot_read_and_an_extra_that_is_missing_are_said_plainly(tmp_path, capsys, monkeypatch):
    assert cli.main(["mcp", "--config", str(tmp_path / "none.toml")]) == 2
    assert "cannot be read" in capsys.readouterr().err
    with pytest.raises(ConfigError, match=r'run: pip install "wardowl\[qdrant\]"'):
        cli._load("wardowl_has_no_such_client", "qdrant")


def test_without_check_it_serves(service, run, monkeypatch):
    served = []
    monkeypatch.setattr("wardowl._mcp_serve.serve", lambda server, what: served.append((server.name, what.transport)))
    assert run(config(service))[0] == 0
    assert run(config(service, identity=oidc(), server=HTTP))[0] == 0
    assert served == [("wardowl", "stdio"), ("wardowl", "http")]


def test_over_stdio_it_runs_with_the_librarys_own_settings(service):
    runs = []
    server = SimpleNamespace(run=lambda **options: runs.append(options))
    serve(server, cli.build(config(service), ENVIRON))
    assert runs == [{}]


def test_the_version(capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["--version"])
    assert stop.value.code == 0
    assert capsys.readouterr().out.strip() == f"wardowl {wardowl.__version__}"


def test_the_guide_names_every_setting_and_its_examples_are_read(service):
    guide = Path(__file__).parents[1] / "docs" / "integrations" / "mcp-server.md"
    text = guide.read_text(encoding="utf-8")
    code = Path(cli.__file__).read_text(encoding="utf-8")
    settings = set(
        re.findall(r'(?:table|server|store)\.(?:text|texts|secret|url|choice|integer|seconds|flag)\("(\w+)"', code)
    )
    assert len(settings) > 40
    assert {name for name in settings if f"`{name}`" not in text} == set()
    local, company, signed_in = re.findall(r"```toml\n(.*?)```", text, re.DOTALL)
    served = cli.build(local, {})
    assert (served.identity.subject, served.transport) == (Subject("ann", ["engineering"]), "stdio")
    assert tomllib.loads(signed_in)["identity"]["token"] == {"env": "KNOWLEDGE_TOKEN"}
    with pytest.raises(ConfigError, match=r"\[identity\] jwks_url: gave no keys"):  # all before it was accepted
        cli.build(company, {"DATABASE_URL": "postgresql://localhost/db", "OPENAI_API_KEY": SECRET})
