"""The `wardowl` command: a permission-aware search tool for AI assistants, from a configuration file.

    wardowl mcp --config wardowl.toml           # serve it
    wardowl mcp --config wardowl.toml --check   # read the file, search once, and say what would be served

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
from typing import Any

import wardowl
from wardowl._config import ConfigError, Settings, Table
from wardowl.authz import AllOf, AuthorizationError, Authorizer, MetadataACLAuthorizer, TenantAuthorizer
from wardowl.retriever import PermissionedRetriever, SearchBackend
from wardowl.types import Embed, Subject

__all__ = ["main"]

_log = logging.getLogger("wardowl")

_NOBODY = Subject("nobody")
_SCOPE = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")  # RFC 6749: they go into a header, between quotes
_NO_TOKEN = ".".join(  # a token's shape, signed by nobody
    base64.urlsafe_b64encode(part).rstrip(b"=").decode()
    for part in (b'{"alg":"RS256","kid":"wardowl-start"}', b"{}", b"none")
)

TABLES = ("store", "embedding", "permissions", "identity", "server")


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


def _embedding(table: Table, timeout: float) -> Embed:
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

    def embed(text: str) -> list[float]:
        try:
            answer = client.post_json("", {"model": model, "input": text, **extra}, "an embedding")
        except AuthorizationError as exc:  # the client's word for any failure; permissions have no part in it
            raise RuntimeError("the embedding service did not answer") from exc
        try:
            vector = [float(x) for x in answer["data"][0]["embedding"]]
        except (KeyError, IndexError, TypeError, ValueError):
            raise RuntimeError("the embedding service gave an answer without an embedding") from None
        if not vector or not all(map(math.isfinite, vector)):
            raise RuntimeError("the embedding service gave an unusable embedding")
        return vector

    return embed


# ---- who may read what, and who is asking ------------------------------------------------------------


def _permissions(table: Table, timeout: float) -> tuple[Authorizer, bool]:
    """The authorizer, and whether each subject needs a tenant."""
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
    return (AllOf(TenantAuthorizer(), authorizer) if tenant else authorizer), tenant


@dataclass(frozen=True)
class Identity:
    """Who is asking: one fixed person, or whoever a token names."""

    subject: Subject  # over stdio, the person at the start; over HTTP, nobody
    verify: Callable[[str], Subject] | None = None
    issuer: str | None = None
    token: str | None = None  # over stdio, the one token, checked again for every search
    scopes: tuple[str, ...] = ()  # over HTTP, what clients are told to ask the provider for


def _identity(table: Table, transport: str, tenant: bool) -> Identity:
    kind = table.choice("kind", ("oidc", "fixed"))
    if kind == "fixed":
        if transport != "stdio":
            raise table.error("kind", "fixed gives everyone who connects one person's access; over http use oidc")
        user = table.text("user")
        groups = table.texts("groups", ())
        attributes = {"tenant": table.text("tenant")} if tenant else {}
        table.finish()
        return Identity(Subject(user, groups, attributes))
    issuer = table.url("issuer")
    audience = table.text("audience")
    keys = table.url("jwks_url", http="never")
    groups_claim = table.text("groups_claim", "groups")
    require_groups = table.flag("require_groups", False)
    tenant_claim = table.text("tenant_claim") if tenant else None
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
    authorizer, tenant = _permissions(settings.table("permissions"), timeout)
    identity = _identity(settings.table("identity"), transport, tenant)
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wardowl", description="Permission-aware retrieval.")
    parser.add_argument("--version", action="version", version=f"wardowl {wardowl.__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    mcp = commands.add_parser("mcp", help="serve a search tool to AI assistants over MCP")
    mcp.add_argument("--config", required=True, type=Path, help="the configuration file (TOML)")
    mcp.add_argument("--check", action="store_true", help="read the file, search once, and stop")
    args = parser.parse_args(argv)
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")  # to standard error
    try:
        mcp_serve = _load("wardowl._mcp_serve", "mcp")
        try:
            text = args.config.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"{args.config} cannot be read: {type(exc).__name__}") from None
        served = build(text, os.environ)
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
