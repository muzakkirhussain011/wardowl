"""Existing Haystack embedding retrievers behind WardowlRetriever."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest
from helpers import corpora, may_read, subjects
from hypothesis import given, settings
from hypothesis import strategies as st

pytest.importorskip("haystack")
from haystack import Document, Pipeline
from haystack.components.builders import PromptBuilder
from haystack.components.retrievers import InMemoryEmbeddingRetriever
from haystack.document_stores.in_memory import InMemoryDocumentStore
from haystack.document_stores.types import DuplicatePolicy

from wardowl import In, InvalidQuery, MetadataACLAuthorizer, PermissionedRetriever, Query, SearchError, Subject
from wardowl.haystack import HaystackEmbeddingBackend, WardowlRetriever

VECTOR = [1.0, 0.0]
ENGINEER = Subject("bob", ["engineering"])
HR = Subject("ann", ["hr"])


@pytest.fixture(params=["memory", "qdrant"])
def populated(request):
    if request.param == "memory":
        store = InMemoryDocumentStore()
        retriever = InMemoryEmbeddingRetriever
    else:
        qdrant = pytest.importorskip("haystack_integrations.document_stores.qdrant")
        from haystack_integrations.components.retrievers.qdrant import QdrantEmbeddingRetriever

        store = qdrant.QdrantDocumentStore(location=":memory:", embedding_dim=2, progress_bar=False)
        retriever = QdrantEmbeddingRetriever
    store.write_documents(
        [
            Document(content="Unclassified", embedding=VECTOR),
            Document(content="Pay bands", embedding=[0.9, 0.1], meta={"allowed_groups": ["hr"]}),
            Document(content="Ask HR", embedding=[0.8, 0.6], meta={"allowed_groups": ["*"]}),
        ]
    )
    try:
        yield store, retriever(document_store=store)
    finally:
        if request.param == "qdrant":
            store.close()


def test_existing_store_ranks_first_then_authorizes_before_the_prompt(populated):
    store, retriever = populated
    raw = retriever.run(query_embedding=VECTOR, top_k=3)["documents"]
    assert [d.content for d in raw] == ["Unclassified", "Pay bands", "Ask HR"]
    search = PermissionedRetriever(HaystackEmbeddingBackend(retriever), MetadataACLAuthorizer(), overfetch=2)
    pipeline = Pipeline()
    pipeline.add_component("search", WardowlRetriever(search, top_k=1))
    pipeline.add_component(
        "prompt",
        PromptBuilder(template="{% for d in documents %}{{ d.content }}{% endfor %}", required_variables=["documents"]),
    )
    pipeline.connect("search.documents", "prompt.documents")
    for user, expected in [(ENGINEER, raw[2]), (HR, raw[1])]:
        result = pipeline.run(
            {"search": {"query": "", "query_embedding": VECTOR, "subject": user}}, include_outputs_from={"search"}
        )
        assert result["prompt"]["prompt"] == expected.content
        (doc,) = result["search"]["documents"]
        assert doc.id == expected.id and doc.score == pytest.approx(expected.score)
        assert doc.meta == {}
    assert store.count_documents() == 3
    revoked = Document(id=raw[1].id, content="Pay bands", embedding=[0.9, 0.1], meta={"allowed_groups": []})
    store.write_documents([revoked], policy=DuplicatePolicy.OVERWRITE)
    assert store.count_documents() == 3
    assert asyncio.run(search.aretrieve(Query(vector=VECTOR), HR, 1)).hits[0].text == "Ask HR"


def test_document_store_guide_runs_as_printed(capsys):
    pytest.importorskip("haystack_integrations.document_stores.qdrant")
    guide = Path(__file__).resolve().parents[1] / "docs/integrations/haystack.md"
    if not guide.exists():
        pytest.skip("docs are omitted from source distributions")
    section = guide.read_text(encoding="utf-8").split("## Use an existing Haystack document store")[1]
    example = section.split("```python\n")[1].split("```")[0]
    expected = section.split("```text\n")[1].split("```")[0]
    exec(compile(example, str(guide), "exec"), {})  # noqa: S102 - run the repository's own example
    assert capsys.readouterr().out == expected


def test_budget_reports_incomplete_instead_of_returning_denied_hits(populated):
    _, retriever = populated
    backend = HaystackEmbeddingBackend(retriever, embed=lambda text: VECTOR)
    limited = PermissionedRetriever(backend, MetadataACLAuthorizer(), max_candidates=2)
    result = limited.retrieve("pay", ENGINEER, 1)
    assert not result.hits and not result.complete
    assert result.examined == 2 and result.strategy == "postfilter"
    with pytest.raises(ValueError):
        PermissionedRetriever(backend, MetadataACLAuthorizer(), strategy="prefilter")


@settings(max_examples=70, deadline=None)
@given(corpora(max_size=20), subjects, st.integers(1, 6))
def test_postfilter_agrees_with_independent_acl_oracle(docs, subject, k):
    candidates = [
        Document(id=d.id, content=d.text, meta=dict(d.metadata), score=1 / (i + 1)) for i, d in enumerate(docs)
    ]
    retriever = Mock()
    retriever.run.side_effect = lambda query_embedding, top_k: {"documents": candidates[:top_k]}
    backend = HaystackEmbeddingBackend(retriever)
    result = PermissionedRetriever(backend, MetadataACLAuthorizer()).retrieve(Query(vector=VECTOR), subject, k)
    assert [h.id for h in result.hits] == [d.id for d in docs if may_read(subject, d)][:k]


@pytest.mark.parametrize(
    "documents",
    [
        None,
        [object()],
        [Document(content="missing score")],
        [Document(content="invalid", score=float("nan"))],
        [Document(score=0.2)],
        [Document(content="extra", score=1.0)] * 2,
    ],
)
def test_invalid_results_stop_retrieval(documents):
    retriever = Mock()
    retriever.run.return_value = {"documents": documents}
    backend = HaystackEmbeddingBackend(retriever)
    with pytest.raises(SearchError):
        PermissionedRetriever(backend, MetadataACLAuthorizer(), max_candidates=1).retrieve(Query(vector=VECTOR), HR, 1)


def test_vectors_take_precedence_and_filters_are_never_silently_ignored():
    retriever, embed = Mock(), Mock()
    retriever.run.return_value = {"documents": []}
    backend = HaystackEmbeddingBackend(retriever, embed)
    assert backend.search(Query("text", VECTOR), 2) == []
    embed.assert_not_called()
    retriever.run.assert_called_once_with(query_embedding=VECTOR, top_k=2)
    assert backend.search("text", 0) == []
    with pytest.raises(ValueError):
        backend.search("text", 2, In("tenant", ["A"]))
    with pytest.raises(InvalidQuery):
        HaystackEmbeddingBackend(retriever).search("text", 2)
    with pytest.raises(TypeError):
        HaystackEmbeddingBackend(object())
    retriever.run.assert_called_once()
