"""How the Chroma backend searches lists by position, and how it stays right beside older records.

A stand-in for a collection (`SearchableChroma`) answers with records in the order of their ids, so
"the nearest" are the first. The tests at the end ask Chroma itself and run when it is installed.
"""

from __future__ import annotations

import json
import math
import uuid
from unittest import mock

import pytest
from helpers import (
    FIELDS,
    QUERY,
    HashingEmbedder,
    SearchableChroma,
    chroma_metadata_of_3_10,
    chroma_where_matches,
    filters,
    labelled_docs,
)
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from wardowl import And, Document, In, Or, matches
from wardowl.backends import chroma
from wardowl.backends.chroma import JSON_KEY, ChromaBackend, _encode_metadata, filter_to_where

EMBED = HashingEmbedder()
MARK = "wardowl::layout"
SMALL = mock.patch.multiple(chroma, _SLOTS=2, _POSITIONS_PER_VALUE=1)  # every path within lists of three


def length(metadata, field):
    value = metadata.get(field)
    return len({(type(v), v) for v in value if type(v) in (int, str)}) if isinstance(value, list) else 0


def names(f):
    return {f.field} if isinstance(f, In) else {name for c in f.clauses for name in names(c)}


def write_as_3_10(collection, docs, **more):
    collection.add(
        ids=[d.id for d in docs],
        documents=[d.text for d in docs],
        metadatas=[chroma_metadata_of_3_10(dict(d.metadata)) for d in docs],
        **more,
    )


def found(backend, k, f):
    return [h.id for h in backend.search(QUERY, k, f)]


# ---- The where, and what is stored -----------------------------------------------------------


@settings(max_examples=300, deadline=None)
@given(
    f=filters,
    docs=labelled_docs(),
    longest=st.dictionaries(st.sampled_from(FIELDS), st.sampled_from([0, 1, 2, 3, math.inf])),
    per_value=st.sampled_from([1, 8]),
)
def test_a_where_by_position_holds_for_every_match_and_else_only_for_longer_lists(f, docs, longest, per_value):
    with mock.patch.object(chroma, "_POSITIONS_PER_VALUE", per_value):
        where = chroma._where_by_position(f, longest)
    assert (where is None) is (chroma._where(f) is None)
    for doc in docs:
        admitted = where is not None and chroma_where_matches(where, _encode_metadata(doc.id, doc.metadata))
        if matches(f, doc.metadata):
            assert admitted
        elif admitted:
            assert any(length(doc.metadata, name) > longest.get(name, 0) for name in names(f))


def test_lists_are_written_by_position_up_to_64_values_and_their_length_always():
    for count in (1, 64, 65, 300):
        stored = _encode_metadata("d", {"groups": [f"g{i}" for i in range(count)], "team": "eng"})
        positions = {key: value for key, value in stored.items() if key.startswith("groups::") and key[8:].isdigit()}
        assert positions == ({f"groups::{i}": f"s:g{i}" for i in range(count)} if count <= 64 else {})
        assert stored["groups::n"] == count and stored[MARK] == 2 and stored["team"] == "eng"
        assert all(stored[f"groups::s:g{i}"] is True for i in range(count))  # what earlier versions search
    # A value listed twice counts once, and 7 is not "7".
    stored = _encode_metadata("d", {"groups": ["7", 7, "7", True, 1.5], "none": [], "other": [None]})
    assert stored == {
        JSON_KEY: json.dumps({"groups": ["7", 7, "7", True, 1.5], "none": [], "other": [None]}, sort_keys=True),
        MARK: 2,
        "groups::n": 2,
        "groups::0": "s:7",
        "groups::1": "i:7",
        "groups::s:7": True,
        "groups::i:7": True,
    }


def test_a_where_by_position_is_a_clause_for_each_position_however_many_values():
    groups = [f"g{i}" for i in range(300)]
    entries = [f"s:{g}" for g in sorted(groups)]
    where = chroma._where_by_position(In("groups", groups), {"groups": 2})
    assert where == {
        "$or": [
            {"groups": {"$in": sorted(groups)}},
            {"groups::0": {"$in": entries}},
            {"groups::1": {"$in": entries}},
            {"groups::n": {"$gt": 2}},
        ]
    }
    # One value on long lists is one clause, as before; so is each where lists are too long for positions.
    one = In("users", ["ann"])
    assert chroma._where_by_position(one, {"users": 9}) == filter_to_where(one)
    assert chroma._where_by_position(one, {"users": 8}) != filter_to_where(one)
    assert chroma._where_by_position(In("groups", groups), {"groups": math.inf}) == filter_to_where(
        In("groups", groups)
    )


def test_a_where_by_position_keeps_its_bounds():
    def where(count, longest):
        return chroma._where_by_position(In("doc_id", [f"d{i}" for i in range(count)]), {"doc_id": longest})

    assert where(29_000, 0) is not None and where(30_000, 0) is None
    assert where(3_200, 8) is not None and where(3_400, 8) is None
    # A clause for each value keeps the bound it had.
    assert where(3_200, math.inf) is not None and where(3_400, math.inf) is None
    cost = chroma._measure(where(29_000, 0))
    assert cost.parameters == 29_000 + 1 + 4 + 1 and cost.characters == len(json.dumps(where(29_000, 0)))


# ---- The search ------------------------------------------------------------------------------


@settings(max_examples=400, deadline=None)
@given(
    docs=labelled_docs(),
    old=st.sets(st.integers(0, 19)),
    fs=st.lists(filters, min_size=1, max_size=4),
    k=st.integers(1, 6),
    candidates=st.integers(1, 12),
    upgrade=st.booleans(),
)
def test_searches_find_the_nearest_matches_whatever_version_wrote_the_records(docs, old, fs, k, candidates, upgrade):
    with SMALL:
        collection = SearchableChroma()
        backend = ChromaBackend(collection, EMBED, fallback_candidates=candidates)
        backend.add([d for i, d in enumerate(docs) if i not in old])
        write_as_3_10(collection, [d for i, d in enumerate(docs) if i in old])
        if upgrade:
            assert backend.upgrade() == len([d for i, d in enumerate(docs) if i in old])
            assert all(m == _encode_metadata(i, backend_metadata(m)) for i, (_, m) in collection.records.items())
        for f in fs:  # one after another: what an earlier search learned must not mislead a later one
            assert found(backend, k, f) == [d.id for d in docs if matches(f, d.metadata)][:k]


def backend_metadata(stored):
    return json.loads(stored[JSON_KEY])


def lists_of(lengths, **more):
    """One chunk for each length, in that order; its list holds a value of its own at the end."""
    return [
        Document(f"d{i:04d}", QUERY, {"groups": [*(f"x{i}-{j}" for j in range(n - 1)), f"own-{i}"], **more})
        for i, n in enumerate(lengths)
    ]


def test_a_search_learns_how_long_the_lists_are_and_remembers_it():
    collection = SearchableChroma()
    backend = ChromaBackend(collection, EMBED)
    backend.add(lists_of([1 + i % 8 for i in range(1500)]))
    wanted = In("groups", [f"own-{i}" for i in range(1400, 1500)])
    expected = [f"d{i}" for i in range(1400, 1410)]
    assert found(backend, 10, wanted) == expected
    # 40 chunks, then 1,000, were other people's with longer lists; the longest of them has 8 values.
    assert [q["n_results"] for q in collection.queries] == [40, 1000, 1000]
    collection.queries.clear()
    assert found(backend, 10, wanted) == expected
    assert [q["n_results"] for q in collection.queries] == [40]
    asked = json.dumps(collection.queries[0]["where"])
    assert '"groups::7"' in asked and '"groups::8"' not in asked


def test_a_few_longer_lists_are_passed_over_without_asking_more_positions():
    collection = SearchableChroma()
    backend = ChromaBackend(collection, EMBED)
    backend.add(lists_of([60] * 30 + [1] * 1500))
    wanted = In("groups", [f"own-{i}" for i in range(1000, 1030)])
    backend._longest["groups"] = 1
    assert found(backend, 10, wanted) == [f"d{i}" for i in range(1000, 1010)]
    assert found(backend, 30, wanted) == [f"d{i}" for i in range(1000, 1030)]
    assert backend._longest == {"groups": 1}


def test_lists_too_long_for_positions_are_searched_value_by_value():
    collection = SearchableChroma()
    backend = ChromaBackend(collection, EMBED)
    backend.add(lists_of([100] * 1200))
    wanted = In("groups", [f"own-{i}" for i in range(1100, 1120)])
    assert found(backend, 5, wanted) == [f"d{i}" for i in range(1100, 1105)]
    assert backend._longest == {"groups": math.inf}
    collection.queries.clear()
    assert found(backend, 5, wanted) == [f"d{i}" for i in range(1100, 1105)]
    assert [q["where"] for q in collection.queries] == [filter_to_where(wanted)]


def test_one_very_long_list_does_not_end_the_search_by_position():
    backend = ChromaBackend(SearchableChroma(), EMBED)
    backend.add(lists_of([100, *[20] * 1100, *[1] * 20]))
    wanted = In("groups", [f"own-{i}" for i in range(1101, 1121)])
    assert found(backend, 5, wanted) == [f"d{i}" for i in range(1101, 1106)]
    assert backend._longest == {"groups": 64}


def test_a_search_goes_on_when_it_is_one_hit_short():
    backend = ChromaBackend(SearchableChroma(), EMBED)
    backend.add(lists_of([1, *[2] * 20, 1]))
    assert found(backend, 2, In("groups", ["own-0", "own-21"])) == ["d0000", "d0021"]


def test_a_search_learns_the_lengths_of_every_field_of_its_filter():
    backend = ChromaBackend(SearchableChroma(), EMBED, fallback_candidates=10)
    others = [Document(f"d{i:02d}", QUERY, {"groups": ["a", "b"], "users": ["c", "d", "e"]}) for i in range(30)]
    backend.add([*others, Document("x", QUERY, {"groups": ["f", "g"], "users": ["h", "i", "j"]})])
    assert found(backend, 1, And(In("groups", ["g", "-"]), In("users", ["j", "-"]))) == ["x"]
    assert found(backend, 1, Or(In("groups", ["g", "-"]), In("users", ["j", "-"]))) == ["x"]
    assert backend._longest == {"groups": 2, "users": 3}


def test_list_fields_that_another_writer_left_never_make_a_chunk_match_nor_hide_one():
    # An `add` between another writer's read and update leaves fields that its JSON copy does not have.
    collection = SearchableChroma()
    backend = ChromaBackend(collection, EMBED, fallback_candidates=3)
    backend.add(lists_of([1] * 12))
    backend._longest["groups"] = 2
    last = In("groups", ["own-11", "-"])
    for doc_id in list(collection.records)[:10]:
        collection.update(ids=[doc_id], metadatas=[{"groups::1": "s:own-11"}])
        assert found(backend, 1, In("groups", [f"own-{int(doc_id[1:])}", "-"])) == [doc_id]
    # More such chunks than candidates, and nothing to learn from them: the search asks value by value.
    assert found(backend, 1, last) == ["d0011"]
    assert collection.queries[-1]["where"] == filter_to_where(last)
    assert backend._longest == {"groups": 2}
    for doc_id in list(collection.records)[:10]:
        collection.update(ids=[doc_id], metadatas=[{"groups::s:own-11": True}])
    assert found(backend, 1, last) == []  # those alone were always passed over, and can hide a chunk
    assert backend.upgrade() == 10
    assert found(backend, 1, last) == ["d0011"]


# ---- Records of earlier versions -------------------------------------------------------------


def test_a_search_asks_every_five_minutes_whether_an_older_version_wrote(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(chroma.time, "monotonic", lambda: clock[0])
    collection = SearchableChroma()
    backend = ChromaBackend(collection, EMBED)
    backend.add([Document("new", QUERY, {"groups": ["hr"]})])
    hr = In("groups", ["hr", "eng"])
    assert found(backend, 5, hr) == ["new"]
    write_as_3_10(collection, [Document("old", QUERY, {"groups": ["hr"]})])
    clock[0] += 299
    assert found(backend, 5, hr) == ["new"]  # the guide says so: "up to five minutes"
    clock[0] += 1
    assert found(backend, 5, hr) == ["new", "old"]
    assert collection.queries[-1]["where"] == filter_to_where(hr)
    collection.queries.clear()
    assert backend.upgrade() == 1
    assert found(backend, 5, hr) == ["new", "old"]  # at once: the upgrade asks again
    assert collection.queries[-1]["where"] != filter_to_where(hr)
    # An earlier version's `set_metadata` removes the fields it does not know, the mark too.
    old = chroma_metadata_of_3_10({"groups": ["eng"]})
    gone = {key: None for key in collection.records["new"][1] if key not in old}
    collection.update(ids=["new"], metadatas=[{**gone, **old}])
    clock[0] += 300
    assert found(backend, 5, In("groups", ["eng"])) == ["new"]


def test_a_collection_that_needs_the_upgrade_is_named_in_the_log_once(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr(chroma.time, "monotonic", lambda: clock[0])
    collection = SearchableChroma()
    backend = ChromaBackend(collection, EMBED)
    backend.add([Document("new", "secret text", {"groups": ["hr"]})])
    found(backend, 5, In("groups", ["hr"]))
    assert caplog.records == []
    write_as_3_10(collection, [Document("old", "secret text", {"groups": ["hr"]})])
    for _ in range(3):
        clock[0] += 300
        found(backend, 5, In("groups", ["hr"]))
    (record,) = caplog.records
    assert record.levelname == "WARNING" and record.name == "wardowl.backends.chroma"
    assert "ChromaBackend.upgrade()" in record.getMessage() and "hr" not in record.getMessage().split()


def test_upgrade_changes_only_list_fields_and_marks_foreign_records():
    collection = SearchableChroma()
    backend = ChromaBackend(collection, EMBED, batch_size=2)
    docs = [Document(f"d{i}", f"text {i}", {"groups": ["hr", i], "team": "eng", "score": 0.5}) for i in range(5)]
    write_as_3_10(collection, docs)
    collection.add(ids=["foreign", "broken"], documents=["f", "b"], metadatas=[{"a::b": 1}, {JSON_KEY: "{not json"}])
    collection.update(ids=["d3"], metadatas=[{"groups::s:stale": True, "groups::7": "s:stale"}])
    before = {i: (text, metadata.get(JSON_KEY)) for i, (text, metadata) in collection.records.items()}
    assert backend.upgrade() == 7
    assert {i: (text, metadata.get(JSON_KEY)) for i, (text, metadata) in collection.records.items()} == before
    assert {d.id: collection.records[d.id][1] for d in docs} == {d.id: _encode_metadata(d.id, d.metadata) for d in docs}
    assert collection.records["foreign"][1] == {"a::b": 1, MARK: 2}
    assert collection.records["broken"][1] == {JSON_KEY: "{not json", MARK: 2}
    assert backend.upgrade() == 0
    assert ChromaBackend(SearchableChroma(), EMBED).upgrade() == 0


def test_upgrade_refuses_a_collection_of_needtoknow_1x():
    collection = SearchableChroma()
    collection.add(ids=["a"], documents=["a"], metadatas=[{"needtoknow_metadata": "{}", "groups::s:hr": True}])
    with pytest.raises(ValueError, match=r"needtoknow 1\.x"):
        ChromaBackend(collection, EMBED).upgrade()


@pytest.mark.parametrize("write", ["add", "set_metadata"])
def test_upgrade_corrects_a_chunk_that_another_writer_changed_meanwhile(write):
    class Interleaved(SearchableChroma):
        """Another writer changes "a" between the upgrade's read and its update, three times."""

        left = 3

        def update(self, ids, metadatas):
            if self.left and not self.writing:
                self.left -= 1
                self.writing = True
                metadata = {"groups": [f"new-{self.left}", "b"]}
                if write == "add":
                    other.add([Document("a", "new text", metadata)])
                else:
                    other.set_metadata({"a": metadata})
                self.writing = False
            super().update(ids, metadatas)

        writing = False

    collection = Interleaved()
    other = ChromaBackend(collection, EMBED)
    write_as_3_10(collection, [Document(i, QUERY, {"groups": ["hr"]}) for i in ("a", "b")])
    assert ChromaBackend(collection, EMBED).upgrade() == 2
    assert collection.left == 0
    assert found(other, 5, In("groups", ["new-0", "x"])) == ["a"]
    assert found(other, 5, In("groups", ["hr", "x"])) == ["b"]
    stored = collection.records["a"][1]
    assert {k: v for k, v in _encode_metadata("a", {"groups": ["new-0", "b"]}).items() if stored.get(k) != v} == {}


# ---- Chroma itself ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def client():
    return pytest.importorskip("chromadb").EphemeralClient()


@pytest.fixture
def collection(client):
    made = client.create_collection(f"lists_{uuid.uuid4().hex}", embedding_function=None)
    yield made
    client.delete_collection(made.name)


CHROMA = settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])


@CHROMA
@given(docs=labelled_docs(), old=st.sets(st.integers(0, 19)), fs=st.lists(filters, min_size=1, max_size=3))
def test_chroma_finds_every_match_among_records_of_both_versions(client, docs, old, fs):
    made = client.create_collection(f"lists_{uuid.uuid4().hex}", embedding_function=None)
    with SMALL:
        backend = ChromaBackend(made, EMBED, fallback_candidates=5)
        new = [d for i, d in enumerate(docs) if i not in old]
        backend.add(new)
        before = [d for i, d in enumerate(docs) if i in old]
        if before:
            write_as_3_10(made, before, embeddings=[EMBED(d.text) for d in before])
        for upgrade in (False, True):
            if upgrade:
                assert backend.upgrade() == len(before)
            for f in fs:
                expected = {d.id for d in docs if matches(f, d.metadata)}
                assert {h.id for h in backend.search(QUERY, 20, f)} == expected
                assert len(backend.search(QUERY, 2, f)) == min(2, len(expected))
    client.delete_collection(made.name)


def test_chroma_answers_filters_as_large_as_wardowl_sends(collection):
    backend = ChromaBackend(collection, EMBED)
    backend.add(
        [
            Document(f"c{i}", QUERY, {"doc_id": f"d{i}", "n": i, "groups": [f"g{i}-{j}" for j in range(8)]})
            for i in range(100)
        ]
    )
    backend._longest["groups"] = 8
    asked, answered = [], []

    class Recorded:
        def __getattr__(self, name):
            return getattr(collection, name)

        def query(self, where=None, **kwargs):
            asked.append(where)
            result = collection.query(where=where, **kwargs)
            answered.append(result["ids"][0])
            return result

    backend.collection = Recorded()
    for f in (
        In("doc_id", [f"d{i}" for i in range(50, 29_900)]),
        In("n", range(50, 14_900)),
        In("groups", [f"g{i}-7" for i in range(50, 3_300)]),
        And(In("doc_id", [f"d{i}" for i in range(50, 29_000)]), Or(In("n", range(90)), In("groups", ["g95-3"]))),
    ):
        expected = {
            f"c{i}"
            for i in range(100)
            if matches(f, {"doc_id": f"d{i}", "n": i, "groups": [f"g{i}-{j}" for j in range(8)]})
        }
        hits = {h.id for h in backend.search(QUERY, 100, f)}
        # Chroma's index is approximate and can leave out a stored chunk, above all among equal vectors as
        # here. Its filter alone is exact, so that one is asked for what the `where` matches.
        assert set(collection.get(where=asked[-1], include=[])["ids"]) == expected and len(expected) >= 41
        assert hits == set(answered[-1]) <= expected
    assert None not in asked and max(chroma._measure(w).parameters for w in asked) > 29_000
