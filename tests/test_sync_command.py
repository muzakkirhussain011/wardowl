"""`wardowl sync` from its file to a real Chroma store, over HTTP, against the made-up site of `sync_model`."""

from __future__ import annotations

import json
import re
import shutil
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

pytest.importorskip("chromadb")

import sync_model as model

from wardowl import cli
from wardowl.sync import _command

SECRET = "s3cret-of-the-indexer"  # noqa: S105
DIMENSIONS = 16


def vector(text):
    found = [0.01] * DIMENSIONS
    for word in text.split():
        found[zlib.crc32(word.encode()) % DIMENSIONS] += 1
    return found


class _Handler(BaseHTTPRequestHandler):
    """The site and the embedding endpoint."""

    world: SimpleNamespace

    def _answer(self, body):
        world, path = self.world, self.path.partition("?")[0]
        world.asked.append((self.command, path))
        for wrong in world.wrong:
            if wrong[0] in path and wrong[2] > 0:
                wrong[2] -= 1
                return self._send(b"{}", wrong[1])
        if path == "/embeddings":
            texts = [body["input"]] if isinstance(body["input"], str) else body["input"]
            world.embedded.append(len(texts))
            data = [{"index": n, "embedding": vector(text)} for n, text in enumerate(texts)]
            return self._send(json.dumps({"data": data[::-1]}).encode(), 200)  # in any order
        with world.lock:
            answer = world.site.answer(self.command.lower(), model.BASE + self.path, None, body)
        return self._send(answer.content, answer.status_code)

    def do_GET(self):
        self._answer(None)

    def do_POST(self):
        self._answer(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

    def _send(self, raw, status):
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    """A site, a file that copies it, and the command."""
    monkeypatch.setenv("TOKEN", SECRET)
    monkeypatch.setattr(_command.time, "sleep", lambda seconds: world.pauses.append(seconds))
    # Site 6 has pages under one, two and three rules that differ.
    world = SimpleNamespace(site=model.FakeSite(6), asked=[], embedded=[], pauses=[], wrong=[], lock=threading.Lock())
    handler = type("_Bound", (_Handler,), {"world": world})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    world.url = f"http://127.0.0.1:{server.server_port}"
    world.state = tmp_path / "sync.state"
    world.tables = {
        "store": {"kind": "chroma", "path": str(tmp_path / "chroma"), "collection": "knowledge"},
        "embedding": {"url": f"{world.url}/embeddings", "model": "small"},
        "atlassian": {
            "site": world.url,
            "user": "indexer@example.com",
            "token": {"env": "TOKEN"},
            "confluence_levels": model.CONFLUENCE_LEVELS,
            "jira_levels": model.JIRA_LEVELS,
        },
        "sync": {
            "state": str(world.state),
            "spaces": list(model.SPACES),
            "projects": list(model.PROJECTS),
            "comments": True,
        },
    }

    def written():
        def value(given):
            if isinstance(given, dict):
                return "{ " + ", ".join(f"{k} = {value(v)}" for k, v in given.items()) + " }"
            return json.dumps(given)

        return "\n".join(
            f"[{name}]\n" + "\n".join(f"{k} = {value(v)}" for k, v in table.items())
            for name, table in world.tables.items()
        )

    def run(*options):
        path = tmp_path / "wardowl.toml"
        path.write_text(written(), encoding="utf-8")
        code = cli.main(["sync", "--config", str(path), *options])
        out, err = capsys.readouterr()
        said = out + err
        assert SECRET not in said
        assert "indexer@" not in said
        assert not model.words(said), "the output holds text of the site"
        assert not world.site.unknown
        return code, said

    def stored():
        """Every chunk, as the backend that `wardowl mcp` opens gives it back."""
        import chromadb

        from wardowl.backends.chroma import ChromaBackend

        client = chromadb.PersistentClient(path=world.tables["store"]["path"])
        collection = client.get_collection(world.tables["store"]["collection"], embedding_function=None)
        hits = ChromaBackend(collection, vector).search("t0q", 10_000)
        return {hit.id: model.Document(hit.id, hit.text, hit.metadata) for hit in hits}

    def wrong():
        """The words that a search would give to other people than the site does."""
        store = model.FakeStore(world.site)
        store.chunks = stored()
        found = store.found()
        right = {word: rule for said, rule in world.site.expected().values() for word in said if rule}
        return {word for word in {*found, *right} if found.get(word) != right.get(word)}

    world.run, world.stored, world.wrong_words = run, stored, wrong
    yield world
    server.shutdown()
    server.server_close()


def test_a_pass_stores_everything_with_its_readers_and_the_next_one_writes_nothing(world):
    code, said = world.run()
    assert code == 0, said
    chunks = world.stored()
    assert len(chunks) > 10
    assert not world.wrong_words()
    first = len(world.embedded)
    assert 1 < first < len(chunks)  # texts go to the embedding service together
    code, said = world.run()
    assert code == 0
    assert " 0 written, 0 with new permissions, 0 removed" in said
    assert world.embedded[first:] == [1]  # the question that finds out the length of the vectors
    assert world.stored() == chunks


def test_each_chunk_gets_the_embedding_of_its_own_text(world):
    import chromadb

    world.run()
    client = chromadb.PersistentClient(path=world.tables["store"]["path"])
    found = client.get_collection("knowledge", embedding_function=None).get(include=["embeddings", "documents"])
    assert len(found["ids"]) > 10
    for text, stored in zip(found["documents"], found["embeddings"], strict=True):
        assert list(stored) == pytest.approx(vector(text), rel=1e-5)


def test_each_change_of_the_site_arrives_with_the_next_pass(world):
    for _ in range(6):
        for _ in range(5):
            world.site.change()
        world.site.settle()
        code, said = world.run()
        assert code == (1 if world.site.closed_sources() else 0), said
        assert not world.wrong_words()


def test_a_chunk_says_where_it_comes_from(world):
    world.run()
    for name, chunk in world.stored().items():
        source, kind, number = name.split("/")[:3] if name.startswith("confluence") else ("jira", "issue", "")
        assert chunk.metadata["source"] == source
        assert chunk.metadata["title"]
        place = f"/wiki/pages/viewpage.action?pageId={number}" if kind != "issue" else "/browse/"
        assert chunk.metadata["url"].startswith(world.url + place)


def test_check_asks_each_side_and_stores_nothing(world, tmp_path):
    code, said = world.run("--check")
    assert code == 0
    assert "confluence: " in said
    assert "jira: " in said
    assert world.embedded == [1]
    assert not world.state.exists()
    assert not (tmp_path / "chroma").exists()


def test_a_space_that_is_not_there_is_named_and_the_pass_is_not_complete(world):
    world.tables["sync"]["spaces"] = ["DOC", "NOPE"]
    code, said = world.run()
    assert code == 1
    assert "NOPE" in said
    assert any(name.startswith("confluence/") for name in world.stored())


def test_what_the_file_no_longer_names_is_removed(world):
    world.run()
    del world.tables["sync"]["spaces"]
    code, said = world.run()
    assert code == 0, said
    assert {name.split("/")[0] for name in world.stored()} == {"jira"}


def test_another_model_writes_everything_again(world):
    world.run()
    before = sum(world.embedded)
    world.tables["embedding"]["model"] = "other"
    code, _ = world.run()
    assert code == 0
    assert sum(world.embedded) == 2 * before


def test_a_lost_or_older_state_file_stops_the_command(world, tmp_path):
    world.run()
    chunks = world.stored()
    shutil.copy(world.state, tmp_path / "older")
    world.state.unlink()
    code, said = world.run()
    assert (code, world.stored()) == (2, chunks)
    assert "more chunks than this state file lists" in said

    shutil.copy(tmp_path / "older", world.state)
    assert world.run()[0] == 0
    key = next(key for key in world.site.expected() if key.startswith("issue/"))
    for _ in range(12):  # enough for more chunks
        world.site.grow(key)
    world.site.settle()
    world.tables["sync"]["chunk_size"] = 200
    assert world.run()[0] == 0
    assert len(world.stored()) > len(chunks)
    shutil.copy(tmp_path / "older", world.state)
    assert world.run()[0] == 2


def test_a_store_that_something_else_emptied_stops_the_command(world):
    world.run()
    world.tables["store"]["collection"] = "another"
    code, said = world.run()
    assert code == 2
    assert not world.stored()
    assert "state" in said


def test_a_store_that_lost_a_chunk_stops_the_command(world):
    import chromadb

    world.run()
    client = chromadb.PersistentClient(path=world.tables["store"]["path"])
    client.get_collection("knowledge", embedding_function=None).delete(ids=[min(world.stored())])
    chunks = world.stored()
    code, said = world.run()
    assert (code, world.stored()) == (2, chunks)
    assert "fewer chunks than this state file lists" in said


def test_a_request_that_is_refused_for_now_is_sent_again(world):
    world.wrong += [["/search/jql", 429, 2], ["/embeddings", 429, 1]]
    code, said = world.run()
    assert code == 0, said
    assert len(world.pauses) == 3
    assert not world.wrong_words()


def test_pages_under_more_rules_than_the_file_allows_are_named_until_it_allows_them(world):
    world.tables["atlassian"] |= {"confluence_levels": 1, "jira_levels": 9}
    for _ in range(2):
        code, said = world.run()
        enough = re.search(
            r"under more rules than confluence_levels holds, .* until it is (\d+) or more: page/\d+", said
        )
        assert code == 0
        assert enough, said
        assert "jira_levels" not in said
    assert world.wrong_words()
    world.tables["atlassian"]["confluence_levels"] = int(enough[1])
    code, said = world.run()
    assert code == 0
    assert "more rules" not in said
    assert not world.wrong_words()


def test_an_error_about_one_item_leaves_it_and_the_others_are_done(world):
    world.run()
    key = next(key for key in world.site.expected() if key.startswith("page/"))
    number = key.partition("/")[2]
    before = {name: chunk for name, chunk in world.stored().items() if name.startswith(f"confluence/{key}/")}
    world.site.grow(key)
    issue = next(key for key in world.site.expected() if key.startswith("issue/"))
    world.site.grow(issue)
    world.site.settle()
    world.wrong.append([f"/pages/{number}", 500, 10_000])
    code, said = world.run()
    assert code == 1
    assert f"page/{number} (" in said
    now = world.stored()
    assert {name: now.get(name) for name in before} == before
    assert not {word for word in world.wrong_words() if world.site.owner[word] != key}
    world.wrong.clear()
    assert world.run()[0] == 0
    assert not world.wrong_words()


def test_a_pass_gives_up_when_nothing_answers(world):
    world.run()
    before = world.stored()
    world.wrong += [["/api/v2/pages", 500, 10_000], ["/api/v2/blogposts", 500, 10_000]]  # the lists still answer
    code, said = world.run()
    assert code == 1
    assert "ended early" in said
    assert world.stored() == before


def test_a_list_that_fails_removes_nothing(world):
    world.run()
    before = world.stored()
    world.wrong.append(["/blogposts", 500, 10_000])
    code, said = world.run()
    assert code == 1
    assert "ended early" in said
    assert world.stored() == before


@pytest.mark.parametrize(
    ("table", "changes", "message"),
    [
        ("sync", {"state": None}, "[sync] state"),
        ("sync", {"spaces": None, "projects": None}, "[sync] spaces: is missing"),
        ("sync", {"spaces": "DOC"}, "[sync] spaces"),
        ("sync", {"spaces": ["DOC,ENG"]}, "[sync] spaces"),
        ("sync", {"projects": ['EX" OR project = "HID']}, "[sync] projects"),
        ("sync", {"chunk_size": 100}, "[sync] chunk_size"),
        ("sync", {"space": ["DOC"]}, "space"),
        ("atlassian", {"jira_levels": None}, "[atlassian] jira_levels"),
        ("atlassian", {"jira_levels": model.CONFLUENCE_LEVELS}, "[atlassian] jira_levels: must differ"),
        ("atlassian", {"token": SECRET}, "token"),
    ],
)
def test_a_file_that_leaves_something_open_is_refused_before_anything_is_asked(world, table, changes, message):
    world.tables[table] |= changes
    world.tables[table] = {k: v for k, v in world.tables[table].items() if v is not None}
    code, said = world.run()
    assert code == 2
    assert message in said
    assert not world.asked
    assert not world.state.exists()


def test_wrong_credentials_are_said_plainly(world):
    world.wrong.append(["/spaces", 401, 10_000])
    code, said = world.run("--check")
    assert code == 2
    assert "confluence could not be listed" in said
