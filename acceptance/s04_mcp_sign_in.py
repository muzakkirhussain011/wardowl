"""Scenario 4, last step: people sign in to `wardowl mcp` from an assistant, as its guide says.

docs/integrations/mcp-server.md: an assistant is given the server's address and the id of an application registered
with the identity provider, and finds the rest itself. Here the assistant is the MCP SDK's own client, and `Browser`
fills in Keycloak's login page for the person. The command is the installed `wardowl`, and it searches the table the
scenario stored, so its answers can be compared with the scenario's.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import http.server
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
import httpx2
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata

BACK = "http://127.0.0.1:3339/callback"  # where the assistant waits; nothing listens, the browser reads the address
ASSISTANT, SCOPE = "assistant", "knowledge"


def register(keycloak: Any, realm: str, mappers: list[dict[str, Any]]) -> None:
    """The guide's steps for Keycloak: a client scope with the mappers, and a public application that may ask for it."""
    attributes = {"include.in.token.scope": "true"}
    scope = {"name": SCOPE, "protocol": "openid-connect", "attributes": attributes}
    there = keycloak.create(f"/{realm}/client-scopes", scope)
    for mapper in mappers:
        keycloak.create(f"/{realm}/client-scopes/{there}/protocol-mappers/models", mapper)
    client = keycloak.create(
        f"/{realm}/clients",
        {
            "clientId": ASSISTANT,
            "publicClient": True,
            "standardFlowEnabled": True,
            "redirectUris": ["http://localhost/*", "http://127.0.0.1/*"],
            "attributes": {"pkce.code.challenge.method": "S256"},
        },
    )
    keycloak.admin("PUT", f"/{realm}/clients/{client}/optional-client-scopes/{there}")


def browse(address: str, username: str, password: str) -> dict[str, str]:
    """Open the address, sign in, consent, and return what the provider sends back to the assistant."""
    cookies: dict[str, str] = {}
    with httpx.Client(timeout=30) as web:

        def go(method: str, url: str, **form: Any) -> httpx.Response:
            # Keycloak marks its cookies Secure. Browsers still send them to this machine over http; httpx does not.
            sent = {"Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())} if cookies else {}
            answer = web.request(method, url, headers=sent, **form)
            for line in answer.headers.get_list("set-cookie"):
                name, _, value = line.split(";", 1)[0].partition("=")
                cookies[name.strip()] = value
            web.cookies.clear()
            return answer

        page = go("GET", address)
        for _ in range(8):
            if page.is_redirect:
                to = urljoin(str(page.url), page.headers["location"])
                if to.startswith(BACK):
                    return {name: values[0] for name, values in parse_qs(urlsplit(to).query).items()}
                page = go("GET", to)
                continue
            form = re.search(r'<form[^>]*action="([^"]+)"', page.text)
            if form is None:
                break
            login = 'name="password"' in page.text
            fields = {"username": username, "password": password} if login else {"accept": "Yes"}
            page = go("POST", urljoin(str(page.url), html.unescape(form[1])), data=fields)
    return {"error": f"the sign-in stopped at a page with status {page.status_code}"}


class Memory:
    """What an assistant keeps: the application's id, and the tokens of the person signed in."""

    def __init__(self) -> None:
        self.tokens: Any = None
        self.client: Any = OAuthClientInformationFull(
            client_id=ASSISTANT, redirect_uris=[BACK], token_endpoint_auth_method="none"
        )

    async def get_tokens(self) -> Any:
        return self.tokens

    async def set_tokens(self, tokens: Any) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> Any:
        return self.client

    async def set_client_info(self, client_info: Any) -> None:
        self.client = client_info


async def ask(server: str, username: str, password: str, questions: list[str], limit: int) -> list[dict[str, Any]]:
    """Sign in and ask, knowing only the server's address and the application's id."""
    back: dict[str, str] = {}

    async def open_browser(address: str) -> None:
        back.update(await asyncio.to_thread(browse, address, username, password))

    async def came_back() -> AuthorizationCodeResult:
        if "code" not in back:
            raise RuntimeError(f"no sign-in: {back.get('error')} {back.get('error_description', '')}")
        return AuthorizationCodeResult(code=back["code"], state=back.get("state"), iss=back.get("iss"))

    about = OAuthClientMetadata(client_name="assistant", redirect_uris=[BACK], token_endpoint_auth_method="none")
    sign_in = OAuthClientProvider(server, about, Memory(), open_browser, came_back)
    async with (
        httpx2.AsyncClient(auth=sign_in, timeout=60) as web,
        Client(streamable_http_client(server, http_client=web)) as client,
    ):
        answers = []
        for question in questions:
            answer = await client.call_tool("search", {"query": question, "limit": limit})
            if answer.is_error:
                raise RuntimeError("the search failed")
            answers.append(answer.structured_content)
        return answers


@contextlib.contextmanager
def embedding(embed: Any) -> Iterator[tuple[str, list[str]]]:
    """The embedding service the command asks, and the texts it was asked for."""
    asked: list[str] = []
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            text = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
            with lock:
                asked.append(text)
                vector = embed(text)
            body = json.dumps({"data": [{"embedding": vector}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            return

    service = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=service.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{service.server_address[1]}/v1/embeddings", asked
    finally:
        service.shutdown()
        service.server_close()


@contextlib.contextmanager
def command(folder: Path, embed_url: str, pg_url: str, table: str, identity: str) -> Iterator[tuple[str, Path]]:
    """`wardowl mcp` with a file like the guide's. Yields the server's address and its log."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    address, config, log = f"http://localhost:{port}/mcp", folder / "wardowl.toml", folder / "wardowl-mcp.log"
    config.write_text(
        f"""[store]
kind = "pgvector"
dsn = {{ env = "DATABASE_URL" }}
table = "{table}"

[embedding]
url = "{embed_url}"
model = "acceptance"

[permissions]
kind = "chunks"
tenant = true

{identity}
[server]
transport = "http"
port = {port}
public_url = "{address}"
""",
        encoding="utf-8",
    )
    program = [sys.executable, "-c", "from wardowl.cli import main; raise SystemExit(main())"]
    environ = os.environ | {"DATABASE_URL": pg_url}
    with open(log, "w") as out:
        running = subprocess.Popen([*program, "mcp", "--config", str(config)], env=environ, stdout=out, stderr=out)
        try:
            for _ in range(150):
                with socket.socket() as probe:
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        break
                if running.poll() is not None:
                    raise RuntimeError(f"wardowl mcp stopped: {log.read_text()[-500:]}")
                time.sleep(0.2)
            yield address, log
        finally:
            running.terminate()
            running.wait(timeout=30)
