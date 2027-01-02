"""Does a search after `wardowl sync` find on a live site exactly what the site lets each person read?

    python atlassian_people_live.py --sync --seed 1

It makes the same spaces, projects and random changes as `confluence_live.py` and `jira_live.py`. After every
round it also edits some texts, runs `wardowl sync` with a file as the guide describes it, opens what
`wardowl mcp` would serve, and searches for the words of every item as both people, who are known by their email
address only. An item counts as found if a passage with its present words comes back. The site's own answer comes
from Atlassian's permission checks, as in those two tests.

A page that includes a page that is closed to the second person is checked as well: Confluence shows both texts
together, and no stored passage of the including page may hold the other's.

The store is a Chroma folder and the embedding service counts words, both on this machine. Nothing it writes holds
a token, an address or an account id, and the folder is deleted at the end.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import random
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from wardowl import Subject, cli

DIMENSIONS = 512
NAMES = ("WARDOWL_LIVE_TOKEN", "WARDOWL_LIVE_KEY")


class _Embedding(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
        data = []
        for n, text in enumerate([asked] if isinstance(asked, str) else asked):
            vector = [0.001] * DIMENSIONS
            for word in text.split():
                vector[zlib.crc32(word.encode()) % DIMENSIONS] += 1
            data.append({"index": n, "embedding": vector})
        raw = json.dumps({"data": data}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: Any) -> None:
        pass


class Searches:
    """The two commands on one file, and what each person finds with them."""

    def __init__(self, lookup: Any, seed: int, folder: Path, embedding: str) -> None:
        self.lookup, self.folder, self.embedding = lookup, folder, embedding
        self.rng = random.Random(f"sync {seed}")
        self.words: dict[str, str] = {}  # the present word of each item
        self.old: set[str] = set()  # words that no text of the site holds any more
        self.report: dict[str, Any] = {"passes": [], "searches": 0, "texts edited": 0, "wrong": []}
        self.round = 0
        self.secret: dict[str, str] = {}

    def file(self, product: str, places: list[str]) -> Path:
        kind = "spaces" if product == "confluence" else "projects"
        path = self.folder / f"{product}.toml"
        path.write_text(
            f"""
[store]
kind = "chroma"
path = {json.dumps(str(self.folder / f"chroma-{product}"))}
collection = "knowledge"
[embedding]
url = {json.dumps(self.embedding)}
model = "words"
[atlassian]
site = {json.dumps(self.lookup.url)}
user = {json.dumps(self.user)}
token = {{ env = "{NAMES[0]}" }}
organization = {json.dumps(self.lookup.organization)}
organization_key = {{ env = "{NAMES[1]}" }}
{product}_levels = 8
[permissions]
kind = "chunks"
[identity]
kind = "fixed"
user = "nobody"
email = "nobody@wardowl.invalid"
[sync]
state = {json.dumps(str(self.folder / f"{product}.state"))}
{kind} = {json.dumps(places)}
""",
            encoding="utf-8",
        )
        return path

    @property
    def user(self) -> str:
        return self._login()[0]

    def _login(self) -> tuple[str, str]:
        header = self.lookup.site.auth._auth_header  # the client this test was given: nobody is asked again
        user, _, token = base64.b64decode(header.split(" ", 1)[1]).decode().partition(":")
        return user, token

    def environ(self) -> dict[str, str]:
        key = self.lookup.admin.headers["Authorization"].split(" ", 1)[1]
        return dict(zip(NAMES, (self._login()[1], key), strict=True))

    def sync(self, path: Path) -> None:
        said = io.StringIO()
        os.environ |= self.environ()
        started = time.monotonic()
        try:
            with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
                code = cli.main(["sync", "--config", str(path)])
        finally:
            for name in NAMES:
                os.environ.pop(name, None)
        text = said.getvalue()
        for private in (*self.environ().values(), self.user, *self.words.values()):
            if private in text:
                self.wrong("the command's output holds something private")
        self.report["passes"].append({"exit code": code, "seconds": round(time.monotonic() - started)})
        if code != 0:
            self.wrong(f"pass {len(self.report['passes'])} ended with {code}")
            print("the sync said:", text[:600].replace(self.lookup.url, "<site>"), flush=True)

    def wrong(self, what: str) -> None:
        self.report["wrong"].append(what)
        print("WRONG:", what, flush=True)

    def edit(self, site: Any, product: str, item: dict[str, Any]) -> None:
        """Give the item a text with one new word in it."""
        word = f"w{item['id']}r{self.round}"
        if product == "jira":
            line = {"type": "paragraph", "content": [{"type": "text", "text": f"text {word}"}]}
            body = {"fields": {"description": {"type": "doc", "version": 1, "content": [line]}}}
            site.call("PUT", f"/issue/{item['id']}", json=body)
        else:
            self.write(site, item["kind"], item["id"], f"<p>text {word}</p>")
        self.old |= {self.words[item["id"]]} if item["id"] in self.words else set()
        self.words[item["id"]] = word
        self.report["texts edited"] += 1

    def write(self, site: Any, kind: str, number: str, storage: str) -> None:
        now = site.call("GET", f"/api/v2/{kind}s/{number}")
        body = {"id": number, "status": "current", "title": now["title"]}
        body |= {"version": {"number": now["version"]["number"] + 1}}
        body |= {"body": {"representation": "storage", "value": storage}}
        site.call("PUT", f"/api/v2/{kind}s/{number}", json=body)

    def include(self, site: Any, items: list[dict[str, Any]], users: dict[str, str]) -> None:
        """A page closed to the second person, and an open one that includes it."""
        space = items[0]["space"]
        for name in ("closed", "including"):
            made = {
                "spaceId": space,
                "title": f"{name} {time.time_ns()}",
                "body": {"representation": "storage", "value": ""},
            }
            page = site.call("POST", "/api/v2/pages", json=made)
            self.secret[name], self.secret[f"{name} title"] = page["id"], page["title"]
        site.restrict("page", self.secret["closed"], "VIEW_RESTRICTED", [], users["administrator"])
        self.secret["word"] = f"zebra{self.secret['closed']}"
        self.write(site, "page", self.secret["closed"], f"<p>{self.secret['word']}</p>")
        link = f'<ac:link><ri:page ri:content-title="{self.secret["closed title"]}" /></ac:link>'
        macro = f'<ac:structured-macro ac:name="include"><ac:parameter ac:name="">{link}</ac:parameter>'
        self.write(site, "page", self.secret["including"], f"<p>before</p>{macro}</ac:structured-macro><p>after</p>")
        shown = site.call("GET", f"/api/v2/pages/{self.secret['including']}", params={"body-format": "view"})
        self.report["Confluence shows the included text on the other page"] = self.secret["word"] in json.dumps(shown)

    def __call__(
        self, site: Any, product: str, emails: dict[str, str], items: list[dict[str, Any]], users: dict[str, str]
    ) -> dict[tuple[str, str], bool]:
        self.round += 1
        if product == "confluence" and not self.secret:
            self.include(site, items, users)
        new = [item for item in items if item["id"] not in self.words]
        for item in new or self.rng.sample(items, len(items) // 4):
            self.edit(site, product, item)
        time.sleep(10)  # the lists of both sites are some seconds behind
        if product == "confluence":
            keys = {i["space"]: site.call("GET", f"/api/v2/spaces/{i['space']}")["key"] for i in items}
        else:
            ids = {i["project"]["id"] for i in items}
            keys = {n: site.call("GET", f"/project/{n}")["key"] for n in ids}
        path = self.file(product, sorted(keys.values()))
        self.sync(path)
        retriever = cli.build(path.read_text(encoding="utf-8"), self.environ()).retriever
        told = {}
        for name, account in users.items():
            person = Subject("someone", attributes={"email": emails[account]})
            for item in items:
                hits = retriever.retrieve(f"text {self.words[item['id']]}", person, k=20).hits
                self.report["searches"] += 1
                told[item["id"], name] = any(self.words[item["id"]] in hit.text.split() for hit in hits)
                if any(self.old & set(hit.text.split()) for hit in hits):
                    self.wrong(f"round {self.round}: {name} found a text the site no longer has")
            if self.secret and product == "confluence":
                for hit in retriever.retrieve(self.secret["word"], person, k=20).hits:
                    if self.secret["word"] in hit.text and (
                        name != "administrator" or f"/{self.secret['closed']}/" not in f"/{hit.id}/"
                    ):
                        self.wrong(f"round {self.round}: {name} found the closed page's text in {hit.id.split('/')[1]}")
        return told


def run(lookup: Any, seed: int) -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Embedding)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    me = lookup.jira.call("GET", "/myself")["accountId"]
    other = lookup.jira.second_user(me)
    emails = lookup.addresses([me, other])
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            lookup.searched = Searches(lookup, seed, Path(folder), f"http://127.0.0.1:{server.server_port}/embeddings")
            kinds = ["--kinds", "page,page,blogpost", "--rounds", "4", "--items", "16"]
            lookup.compare(emails, "confluence", ["--seed", str(seed), "--other", other, *kinds])
            size = ["--rounds", "4", "--issues", "20"]
            lookup.compare(emails, "jira", ["--seeds", str(seed), "--other", other, *size])
    finally:
        server.shutdown()
    report = {"seed": seed, **lookup.report, "sync": lookup.searched.report}
    print(json.dumps(report, indent=1))
    return int(bool(lookup.report["differences"] or lookup.searched.report["wrong"]))
