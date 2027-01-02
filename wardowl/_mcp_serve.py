"""Serves what a configuration file describes over MCP. Needs the `mcp` extra."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import anyio.to_thread
from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings

from wardowl._config import ConfigError
from wardowl.authz import AuthorizationError
from wardowl.mcp import add_search_tool
from wardowl.types import Subject

if TYPE_CHECKING:
    from collections.abc import Callable

    from wardowl.cli import Served
    from wardowl.retriever import PermissionedRetriever, RetrievalResult

__all__ = ["make_server", "serve"]

_log = logging.getLogger("wardowl")


class _Verifier:
    """Checks each request's token once, and hands the subject it proves to the tool with the token."""

    def __init__(self, verify: Callable[[str], Subject]) -> None:
        self._verify = verify

    async def verify_token(self, token: str) -> AccessToken | None:
        from wardowl.server import InvalidToken

        try:  # it may fetch the provider's keys: keep it off the event loop
            who = await anyio.to_thread.run_sync(self._verify, token)
        except InvalidToken:
            return None
        claims = {"groups": sorted(who.groups), "attributes": dict(who.attributes)}
        return AccessToken(token=token, client_id="wardowl", scopes=[], subject=who.id, claims=claims)


class _WhileValid:
    """A retriever for the person one token names, who is asked for again at every search: a token that has
    expired, or whose key was withdrawn, ends their access while the program runs on."""

    def __init__(self, retriever: PermissionedRetriever, verify: Callable[[str], Subject], token: str) -> None:
        self._retriever = retriever
        self._verify = verify
        self._token = token

    async def aretrieve(self, query: str, subject: Subject, k: int) -> RetrievalResult:
        from wardowl.server import InvalidToken

        try:
            who = await anyio.to_thread.run_sync(self._verify, self._token)
        except InvalidToken:
            _log.error("wardowl's token is no longer accepted; start it again with a new one")
            raise AuthorizationError("the token is no longer accepted") from None
        except AuthorizationError:
            _log.error("wardowl could not fetch the identity provider's keys, so it searched nothing")
            raise
        return await self._retriever.aretrieve(query, who, k)


def _subject(token: AccessToken) -> Subject:
    claims = token.claims
    if not token.subject or claims is None:
        raise ValueError("the request's token was not checked by this server")
    return Subject(token.subject, claims["groups"], claims["attributes"])


def make_server(served: Served) -> MCPServer[Any]:
    """The server, with its one tool and, over HTTP, the check every request passes first."""
    server: MCPServer[Any]
    identity = served.identity
    if served.transport != "http":
        server = MCPServer(served.name)
        retriever: Any = served.retriever
        if identity.verify is not None and identity.token is not None:
            retriever = _WhileValid(retriever, identity.verify, identity.token)
        add_search_tool(server, retriever, identity.subject, **served.tool)
        return server
    if identity.verify is None or identity.issuer is None or served.public_url is None:
        raise ValueError("a server for several users needs a check of their tokens")
    if "scopes_supported" not in AuthSettings.model_fields:  # it would be ignored, and nobody could sign in
        raise ConfigError('[server] transport: http needs version 2.4 or later of mcp; run: pip install "mcp>=2.4"')
    server = MCPServer(
        served.name,
        token_verifier=_Verifier(identity.verify),
        auth=AuthSettings.model_validate(
            {
                # As text: an AnyHttpUrl puts a "/" after an address without a path. Some clients compare the issuer
                # with the provider's own, character by character, and would not sign in.
                "issuer_url": identity.issuer,
                "resource_server_url": served.public_url,
                "required_scopes": [],
                # What clients ask the provider for; no token is checked for it. With an empty list some clients send
                # a request that Keycloak refuses.
                "scopes_supported": list(identity.scopes),
                "validate_token_resource": False,  # the verifier has checked whom the token is for: its audience
            }
        ),
    )
    add_search_tool(server, served.retriever, _subject, **served.tool)
    return server


def serve(server: MCPServer[Any], served: Served) -> None:
    if served.transport == "http":
        address = urlsplit(served.public_url or "")
        here = f"{served.host}:{served.port}"
        server.run(
            transport="streamable-http",
            host=served.host,
            port=served.port,
            streamable_http_path=address.path or "/",
            stateless_http=True,  # every request proves who is asking, and no session outlives its token
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=True, allowed_hosts=[address.netloc, here], allowed_origins=[]
            ),
        )
    else:
        server.run()
