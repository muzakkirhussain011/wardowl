"""The `wardowl` command: a permission-aware search tool for AI assistants, from a configuration file.

    wardowl mcp --config wardowl.toml           # serve it
    wardowl mcp --config wardowl.toml --check   # read the file, search once, and say what would be served
    wardowl sync --config wardowl.toml          # fill its store from Confluence and Jira, once

It builds what `wardowl.mcp` and the stores' pages describe, and nothing else. There is no setting that
searches without permissions, and the file holds no secrets: those come from the environment.
"""

from __future__ import annotations

import argparse
import base64
import importlib
import logging
import math
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlencode, urlsplit

import wardowl
from wardowl._config import ConfigError, Settings, Table
from wardowl.authz import (
    AllOf,
    AnyOf,
    AuthorizationError,
    Authorizer,
    MappedAuthorizer,
    MetadataACLAuthorizer,
    TenantAuthorizer,
)
from wardowl.retriever import PermissionedRetriever, SearchBackend
from wardowl.types import Embed, Subject

__all__ = ["main"]

_log = logging.getLogger("wardowl")

Patiently = Callable[[Callable[[], tuple[int, Any]]], tuple[int, Any]]  # how a long pass repeats a request

_NOBODY = Subject("nobody")
_SCOPE = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")  # RFC 6749: they go into a header, between quotes
_NO_TOKEN = ".".join(  # a token's shape, signed by nobody
    base64.urlsafe_b64encode(part).rstrip(b"=").decode()
    for part in (b'{"alg":"RS256","kid":"wardowl-start"}', b"{}", b"none")
)

TABLES = ("store", "embedding", "permissions", "atlassian", "identity", "server", "sync")


@dataclass(frozen=True)
class Served:
    """What a configuration file describes."""

    retriever: PermissionedRetriever
    identity: Identity
    name: str
    transport: str
    host: str
    port: int
    public_url: str | None
    tool: Mapping[str, Any]  # arguments of add_search_tool
    summary: str


def _load(module: str, extra: str) -> Any:
    """Import a client that an extra installs, or say which one."""
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as exc:
        raise ConfigError(f'{exc.name} is not installed; run: pip install "wardowl[{extra}]"') from None


# ---- the store -----------------------------------------------------------------------------------


def _qdrant(table: Table, embed: Embed, timeout: float) -> SearchBackend:
    url = table.url("url", http="asked")
    key = table.secret("api_key", None)
    collection = table.text("collection")
    options = {
        "content_key": table.text("content_key", "page_content"),
        "metadata_key": table.text("metadata_key", "metadata"),
        "vector_name": table.text("vector_name", None),
    }
    table.finish()
    client = _load("qdrant_client", "qdrant").QdrantClient(url=url, api_key=key, timeout=math.ceil(timeout))
    from wardowl.backends.qdrant import QdrantBackend

    return QdrantBackend(client, collection, embed, **options)


def _pgvector(table: Table, embed: Embed, timeout: float) -> SearchBackend:
    dsn = table.secret("dsn")
    name = table.text("table", "wardowl_chunks")
    size = table.integer("connections", 4)
    table.finish()
    pool = _load("psycopg_pool", "pgvector").ConnectionPool(dsn, min_size=1, max_size=size, timeout=timeout, open=True)
    from wardowl.backends.pgvector import PgVectorBackend

    return PgVectorBackend(pool, embed, table=name, statement_timeout=timeout)


def _elasticsearch(table: Table, embed: Embed, timeout: float) -> SearchBackend:
    url = table.url("url", http="asked")
    key = table.secret("api_key", None)
    index = table.text("index")
    table.finish()
    client = _load("elasticsearch", "elasticsearch").Elasticsearch(url, api_key=key, request_timeout=timeout)
    from wardowl.backends.elasticsearch import ElasticsearchBackend

    return ElasticsearchBackend(client, index, embed)


def _opensearch(table: Table, embed: Embed, timeout: float) -> SearchBackend:
    url = table.url("url", http="asked")
    user = table.text("user", None)
    password = table.secret("password", None)
    index = table.text("index")
    table.finish()
    if (user is None) != (password is None):
        raise table.error("user", "and password go together")
    login = None if user is None else (user, password)
    client = _load("opensearchpy", "opensearch").OpenSearch(hosts=[url], http_auth=login, timeout=timeout)
    from wardowl.backends.opensearch import OpenSearchBackend

    return OpenSearchBackend(client, index, embed)


def _chroma(table: Table, embed: Embed, timeout: float) -> SearchBackend:
    path = table.text("path")
    collection = table.text("collection")
    table.finish()
    if not Path(path).is_dir():  # Chroma would create an empty database there
        raise table.error("path", "is not a folder")
    client = _load("chromadb", "chroma").PersistentClient(path=path)
    from wardowl.backends.chroma import ChromaBackend

    return ChromaBackend(client.get_collection(collection, embedding_function=None), embed)


_STORES = {
    "chroma": _chroma,
    "elasticsearch": _elasticsearch,
    "opensearch": _opensearch,
    "pgvector": _pgvector,
    "qdrant": _qdrant,
}


# ---- the question's embedding ----------------------------------------------------------------------


class _Embedding:
    """An endpoint that answers like OpenAI's `/v1/embeddings`."""

    def __init__(self, client: Any, options: Mapping[str, Any], patiently: Patiently | None) -> None:
        self._client = client
        self._options = options
        self._patiently = patiently

    def __call__(self, text: str) -> list[float]:
        return self._ask(text, 1)[0]

    def many(self, texts: Sequence[str]) -> list[list[float]]:
        """One embedding for each text, in their order, from one request."""
        return self._ask(list(texts), len(texts))

    def _ask(self, given: str | list[str], count: int) -> list[list[float]]:
        body = {**self._options, "input": given}

        def ask() -> tuple[int, Any]:
            return self._client.read_json("", "an embedding", body)  # type: ignore[no-any-return]

        try:
            status, answer = ask() if self._patiently is None else self._patiently(ask)
        except AuthorizationError as exc:  # the client's word for any failure; permissions have no part in it
            raise RuntimeError("the embedding service did not answer") from exc
        if status != 200:
            raise RuntimeError("the embedding service did not answer") from AuthorizationError(f"HTTP {status}")
        try:
            entries = answer["data"]
            if count > 1:
                entries = sorted(entries, key=lambda entry: entry["index"])
                if [entry["index"] for entry in entries] != list(range(count)):
                    raise RuntimeError("the embedding service left out some of the texts")
            vectors = [[float(x) for x in entry["embedding"]] for entry in entries[:count]]
            if len(vectors) != count:
                raise IndexError
        except (KeyError, IndexError, TypeError, ValueError):
            raise RuntimeError("the embedding service gave an answer without an embedding") from None
        if not all(vector and all(map(math.isfinite, vector)) for vector in vectors):
            raise RuntimeError("the embedding service gave an unusable embedding")
        return vectors


def _embedding(table: Table, timeout: float, patiently: Patiently | None = None) -> _Embedding:
    """Ask an endpoint that answers like OpenAI's `/v1/embeddings`. There is no default address: a question
    goes only where the file says."""
    from wardowl.authorizers._http import JsonClient

    url = table.url("url", http="asked")
    model = table.text("model")
    key = table.secret("api_key", None)
    size = table.integer("dimensions", None)
    table.finish()
    try:
        client = JsonClient(
            url,
            service="embedding",
            timeout=timeout,
            headers={} if key is None else {"Authorization": f"Bearer {key}"},
            allow_insecure=table.flag("allow_insecure", False),
        )
    except ValueError as exc:
        raise table.error("url", str(exc)) from None
    extra = {} if size is None else {"dimensions": size}
    return _Embedding(client, {"model": model, **extra}, patiently)


# ---- who may read what, and who is asking ------------------------------------------------------------


def _permissions(table: Table, timeout: float, others: Sequence[Authorizer]) -> tuple[Authorizer, bool]:
    """The authorizer, and whether each subject needs a tenant. What one of `others` allows may be read too."""
    kind = table.choice("kind", ("chunks", "openfga"))
    tenant = table.flag("tenant", False)
    authorizer: Authorizer
    if kind == "chunks":
        users = table.text("users_field", "allowed_users")
        groups = table.text("groups_field", "allowed_groups")
        table.finish()
        authorizer = MetadataACLAuthorizer(users_field=users, groups_field=groups)
    else:
        from wardowl.authorizers.openfga import OpenFGAAuthorizer

        url = table.url("url", http="asked")
        store = table.text("store_id")
        token = table.secret("token", None)
        options = {
            "authorization_model_id": table.text("model_id", None),
            "relations": {"read": table.text("relation", "viewer")},
            "object_type": table.text("object_type", "document"),
            "user_type": table.text("user_type", "user"),
            "resource_field": table.text("resource_field", "doc_id"),
            "contextual_groups": table.flag("contextual_groups", True),
            "consistency": table.text("consistency", None),
            "headers": None if token is None else {"Authorization": f"Bearer {token}"},
            "timeout": timeout,
            "allow_insecure": table.flag("allow_insecure", False),
        }
        table.finish()
        try:
            authorizer = OpenFGAAuthorizer(url, store, **options)
        except ValueError as exc:
            raise table.error("consistency" if "consistency" in str(exc) else "url", str(exc)) from None
    if others:
        authorizer = AnyOf(authorizer, *others)
    return (AllOf(TenantAuthorizer(), authorizer) if tenant else authorizer), tenant


class _Refused(Exception):
    """An answer with an HTTP status that says no."""

    def __init__(self, response: _Answer) -> None:
        super().__init__(f"HTTP {response.status_code}")
        self.response = response


class _Answer(NamedTuple):
    status_code: int
    body: Any

    def json(self) -> Any:
        return self.body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise _Refused(self)


class _Reader:
    """The HTTP client `AtlassianPeople` asks for, over wardowl's own. Others log the address of each request,
    which holds the reader's account. It sends its credentials to these addresses only."""

    def __init__(
        self, urls: Sequence[str], authorization: str, timeout: float, patiently: Patiently | None = None
    ) -> None:
        from wardowl.authorizers._http import JsonClient

        self._patiently = patiently

        headers = {"Authorization": authorization, "Accept": "application/json"}
        self._clients = {
            origin: JsonClient(origin, service="Atlassian", timeout=timeout, headers=headers)
            for origin in {self._split(url)[0] for url in urls}
        }

    @staticmethod
    def _split(url: str) -> tuple[str, str]:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}", parts.path

    def get(self, url: str, params: Mapping[str, str | int], headers: Mapping[str, str]) -> _Answer:
        return self._send(url, f"?{urlencode(params)}", None)

    def post(self, url: str, json: Mapping[str, Any], headers: Mapping[str, str]) -> _Answer:
        return self._send(url, "", json)

    def _send(self, url: str, query: str, body: Mapping[str, Any] | None) -> _Answer:
        origin, path = self._split(url)

        def ask() -> tuple[int, Any]:
            return self._clients[origin].read_json(path + query, "Atlassian", body)

        return _Answer(*(ask() if self._patiently is None else self._patiently(ask)))


def _atlassian(table: Table, timeout: float) -> list[Authorizer]:
    """One authorizer for each product. Each asks whether the reader may use that product at all."""
    from wardowl.sync import AccessLevels, atlassian

    site = table.url("site")
    jira_url = table.url("jira_url", None) or site
    confluence_url = table.url("confluence_url", None) or site.rstrip("/") + "/wiki"
    login = f"{table.text('user')}:{table.secret('token')}".encode()
    organization = table.text("organization")
    key = table.secret("organization_key")
    levels = {"confluence": table.integer("confluence_levels", None), "jira": table.integer("jira_levels", None)}
    max_age = table.seconds("remember", 300.0)
    table.finish()
    used = [count for count in levels.values() if count is not None]
    if not used:
        raise table.error("confluence_levels", "is missing, and so is jira_levels; give the one you index, or both")
    if len(used) != len(set(used)):
        # The fields are named after the count: with one count, each product's readers would be let into the other.
        raise table.error("jira_levels", "must differ from confluence_levels, or nothing tells their chunks apart")
    try:
        people = atlassian.AtlassianPeople(
            _Reader((jira_url, confluence_url), f"Basic {base64.b64encode(login).decode()}", timeout),
            jira_url,
            _Reader((atlassian._ADMIN,), f"Bearer {key}", timeout),
            organization,
            confluence_url=confluence_url,
            max_age=max_age,
        )
    except ValueError:  # the addresses and the seconds have been checked above
        raise table.error("organization", "is not an id as Atlassian shows it with the organization's key") from None
    try:
        people.check([product for product, count in levels.items() if count is not None])
    except AuthorizationError as exc:
        raise table.error("site", f"cannot look people up: {exc}") from None

    def found(member: Callable[[str], Subject | None]) -> Callable[[Subject], Subject | None]:
        def reader(subject: Subject) -> Subject | None:
            account = people.account(subject.attributes.get("email", ""))
            return None if account is None else member(account)

        return reader

    members = {"confluence": people.in_confluence, "jira": people.in_jira}
    return [
        MappedAuthorizer(found(members[product]), AccessLevels(count).authorizer(), max_staleness=max_age)
        for product, count in levels.items()
        if count is not None
    ]


@dataclass(frozen=True)
class Identity:
    """Who is asking: one fixed person, or whoever a token names."""

    subject: Subject  # over stdio, the person at the start; over HTTP, nobody
    verify: Callable[[str], Subject] | None = None
    issuer: str | None = None
    token: str | None = None  # over stdio, the one token, checked again for every search
    scopes: tuple[str, ...] = ()  # over HTTP, what clients are told to ask the provider for


def _identity(table: Table, transport: str, tenant: bool, email: bool) -> Identity:
    kind = table.choice("kind", ("oidc", "fixed"))
    if kind == "fixed":
        if transport != "stdio":
            raise table.error("kind", "fixed gives everyone who connects one person's access; over http use oidc")
        user = table.text("user")
        groups = table.texts("groups", ())
        attributes = {"tenant": table.text("tenant")} if tenant else {}
        if email:
            attributes["email"] = table.text("email")
        table.finish()
        return Identity(Subject(user, groups, attributes))
    issuer = table.url("issuer")
    audience = table.text("audience")
    keys = table.url("jwks_url", http="never")
    groups_claim = table.text("groups_claim", "groups")
    require_groups = table.flag("require_groups", False)
    tenant_claim = table.text("tenant_claim") if tenant else None
    email_claim = table.text("email_claim", "email") if email else None
    verified = table.flag("require_verified_email", True) if email else True
    if verified and email_claim not in (None, "email"):
        raise table.error("email_claim", "is never verified by a provider; only email is. See require_verified_email")
    leeway = table.seconds("leeway", 0)
    token = table.secret("token") if transport == "stdio" else None
    scopes = table.texts("scopes", ("openid",)) if transport == "http" else []
    if not all(_SCOPE.fullmatch(s) for s in scopes):
        raise table.error("scopes", "holds a name with a space, a quote or another sign that no scope may have")
    table.finish()
    server: Any = _load("wardowl.server", "server")
    verify = server.OIDCAuthenticator(
        issuer,
        audience,
        keys,
        groups_claim=groups_claim,
        require_groups=require_groups,
        tenant_claim=tenant_claim,
        email_claim=email_claim,
        require_verified_email=verified,
        leeway=leeway,
    )
    try:
        # Over HTTP there is no token yet: one that names no published key shows whether the keys can be had.
        return Identity(verify(token or _NO_TOKEN), verify, issuer, token)
    except server.InvalidToken as exc:
        if token is None:
            return Identity(_NOBODY, verify, issuer, scopes=tuple(scopes))
        # PyJWT's own text may quote the token's claims, so only the name of the check is given.
        reason = str(exc) if exc.__cause__ is None else server._failed_check(exc.__cause__)
        raise table.error("token", f"was refused ({reason})") from None
    except AuthorizationError:
        raise table.error("jwks_url", "gave no keys; is it the provider's address for them?") from None


# ---- the whole file ------------------------------------------------------------------------------------


def build(text: str, environ: Mapping[str, str]) -> Served:
    """Everything the file describes, connected and ready, or a `ConfigError` that says what to change."""
    settings = Settings(text, environ, TABLES)
    server = settings.table("server", optional=True)
    transport = server.choice("transport", ("stdio", "http"), "stdio")
    name = server.text("name", "wardowl")
    timeout = server.seconds("timeout", 10.0)
    limit = server.integer("limit", 5)
    tool = {
        "limit": limit,
        "max_limit": server.integer("max_limit", max(20, limit), least=limit),
        "metadata": tuple(server.texts("metadata", ())),
        "retrieval_timeout": timeout,
    }
    description = server.text("description", None)
    if description is not None:
        tool["description"] = description
    host, port, public_url = "127.0.0.1", 8000, None
    if transport == "http":
        host = server.text("host", host)
        port = server.integer("port", port)
        public_url = server.url("public_url")
    server.finish()

    # Permissions and identity first: nothing connects to a store until both are settled.
    atlassian = _atlassian(settings.table("atlassian"), timeout) if settings.has("atlassian") else []
    authorizer, tenant = _permissions(settings.table("permissions"), timeout, atlassian)
    identity = _identity(settings.table("identity"), transport, tenant, bool(atlassian))
    embed = _embedding(settings.table("embedding"), timeout)
    store = settings.table("store")
    kind = store.choice("kind", tuple(_STORES))
    try:
        backend = _STORES[kind](store, embed, timeout)
    except ConfigError:
        raise
    except Exception as exc:  # a client's message can name hosts, users and keys
        _log.debug("wardowl could not open the store", exc_info=True)
        raise ConfigError(
            f"[store] could not be opened ({type(exc).__name__}); "
            "check its address, its key and the name of what it holds"
        ) from None
    retriever = PermissionedRetriever(backend, authorizer, search_timeout=timeout)
    who = "one fixed user"
    if identity.verify is not None:
        who = "the user of each request's token" if identity.token is None else "the user of one token"
    return Served(
        retriever=retriever,
        identity=identity,
        name=name,
        transport=transport,
        host=host,
        port=port,
        public_url=public_url,
        tool=tool,
        summary=f"store: {kind}; permissions: {type(authorizer).__name__}; identity: {who}; transport: {transport}",
    )


def try_out(served: Served) -> None:
    """Search once, as a user nobody has given anything, through the embedding, the permissions and the store."""
    attributes = {"tenant": "wardowl-check"}
    try:
        served.retriever.retrieve("wardowl check", Subject("wardowl-check", attributes=attributes), k=1)
    except Exception as exc:
        _log.debug("wardowl's trial search failed", exc_info=True)
        part = "[permissions]" if isinstance(exc, AuthorizationError) else "[store] or [embedding]"
        cause = type(exc.__cause__ or exc).__name__
        raise ConfigError(f"a trial search failed ({cause}); look at {part}") from None


def _say(message: str) -> None:
    print(f"wardowl: {message}", file=sys.stderr)  # over stdio, standard output belongs to the protocol


def _text(config: Path) -> str:
    try:
        return config.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{config} cannot be read: {type(exc).__name__}") from None


def _sync(config: Path, check: bool) -> int:
    """One pass: 0 when everything was read and stored, 1 when something is left to do, 2 for the file itself."""
    from wardowl.sync import _command
    from wardowl.sync._state import StateError

    try:
        job = _command.build(_text(config), os.environ)
        if check:
            _say(job.check())
            return 0
        reports = job.run()
    except (ConfigError, StateError) as exc:
        _say(str(exc))
        return 2
    except Exception as exc:  # a client's message can name hosts, users and keys
        _log.debug("wardowl's pass ended early", exc_info=True)
        _say(f"the pass ended early ({type(exc).__name__}); what it had not reached is as it was")
        return 1
    for name, report in reports.items():
        _say(_command.told(name, report))
    return 0 if all(report.complete for report in reports.values()) else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wardowl", description="Permission-aware retrieval.")
    parser.add_argument("--version", action="version", version=f"wardowl {wardowl.__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    mcp = commands.add_parser("mcp", help="serve a search tool to AI assistants over MCP")
    mcp.add_argument("--config", required=True, type=Path, help="the configuration file (TOML)")
    mcp.add_argument("--check", action="store_true", help="read the file, search once, and stop")
    sync = commands.add_parser("sync", help="fill the store from Confluence and Jira, with their permissions")
    sync.add_argument("--config", required=True, type=Path, help="the configuration file (TOML)")
    sync.add_argument("--check", action="store_true", help="read the file, ask each side once, and store nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")  # to standard error
    if args.command == "sync":
        return _sync(args.config, args.check)
    try:
        mcp_serve = _load("wardowl._mcp_serve", "mcp")
        served = build(_text(args.config), os.environ)
        try:
            server = mcp_serve.make_server(served)
        except ConfigError:
            raise
        except ValueError:
            raise ConfigError("[server] public_url or [identity] issuer is not a complete web address") from None
        if args.check:
            try_out(served)
    except ConfigError as exc:
        _say(str(exc))
        return 2
    _say(served.summary)
    if not args.check:
        _log.setLevel(logging.INFO)  # each refused token, with the check it failed
        mcp_serve.serve(server, served)
    return 0
