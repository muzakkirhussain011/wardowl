# Haystack

```bash
pip install "wardowl[haystack]"
```

`WardowlRetriever` adds document-level access control to a Haystack RAG pipeline. It returns only
the chunks the authenticated user may read, using any wardowl backend and authorizer.
The extra requires `haystack-ai` 2.24 or later. CI tests that version and the current Haystack 3 release.

## Run a permission-aware pipeline

This example runs locally without a model or vector database. Both employees ask the same
question. Only the HR employee can retrieve the salary document.

```python
from haystack import Pipeline

from wardowl import Document, InMemoryBackend, MetadataACLAuthorizer, PermissionedRetriever, Subject
from wardowl.haystack import WardowlRetriever

backend = InMemoryBackend(
    [
        Document("handbook", "Annual leave is 25 days.", {"allowed_groups": ["*"]}),
        Document("salaries", "Salary bands by job grade.", {"allowed_groups": ["hr"]}),
    ]
)
retriever = PermissionedRetriever(backend, MetadataACLAuthorizer())
pipeline = Pipeline()
pipeline.add_component("retriever", WardowlRetriever(retriever, top_k=5))

for subject in (Subject("bob", groups=["engineering"]), Subject("alice", groups=["hr"])):
    result = pipeline.run({"retriever": {"query": "salary bands", "subject": subject}})
    print(subject.id, [doc.id for doc in result["retriever"]["documents"]])
    # bob []
    # alice ['salaries']
```

In an application, use the authenticated session to construct the subject for each run. Connect
`retriever.documents` to the component that builds the prompt.

## Use an existing Haystack document store

New in 3.3. Pass the store's **embedding retriever** to `HaystackEmbeddingBackend`.
The store still owns indexing and similarity search. Wardowl checks the ranked candidates
and gives `PromptBuilder` only the documents the authenticated user may read.

If you already indexed the documents with embeddings and permissions, pass your retriever to
`build_pipeline` below. The example uses trusted `allowed_groups` metadata. A missing ACL grants
nothing. For a multi-tenant index, combine the ACL with
[tenant isolation](../combining.md) and provide the authenticated tenant on every request.

**Where the check runs.** The application receives candidates before authorization. Use a trusted
retriever and keep raw candidates out of logs, traces and any parallel path to the prompt.
If filtering must run inside the store, use a native wardowl backend such as
[Qdrant](qdrant.md) with its documented collection layout.

### Run the same pipeline with two stores

Install both integrations for this example. Fixed vectors keep the example local and rank
the HR document first for both users. The two calls at the end switch the store and retriever.
With `top_k=1`, Bob receives the next permitted result and Alice receives the HR document.

```bash
python -m pip install "wardowl[haystack]>=3.3" "qdrant-haystack==15.0.1"
```

```python
from haystack import Document, Pipeline
from haystack.components.builders import PromptBuilder
from haystack.components.retrievers import InMemoryEmbeddingRetriever
from haystack.document_stores.in_memory import InMemoryDocumentStore
from haystack_integrations.components.retrievers.qdrant import QdrantEmbeddingRetriever
from haystack_integrations.document_stores.qdrant import QdrantDocumentStore

from wardowl import MetadataACLAuthorizer, PermissionedRetriever, Subject
from wardowl.haystack import HaystackEmbeddingBackend, WardowlRetriever


def build_pipeline(retriever):
    backend = HaystackEmbeddingBackend(retriever)
    search = PermissionedRetriever(backend, MetadataACLAuthorizer())
    pipe = Pipeline()
    pipe.add_component("search", WardowlRetriever(search, top_k=1))
    template = "{{ question }} {% for doc in documents %}{{ doc.content }}{% endfor %}"
    pipe.add_component("prompt", PromptBuilder(template=template, required_variables=["question", "documents"]))
    pipe.connect("search.documents", "prompt.documents")
    return pipe


def demo(store, retriever_class):
    # For an existing store with embeddings and permissions, skip these sample writes.
    store.write_documents(
        [
            Document(content="Grade 5 pays $90k.", embedding=[1.0, 0.0], meta={"allowed_groups": ["hr"]}),
            Document(content="Ask HR about pay bands.", embedding=[0.8, 0.6], meta={"allowed_groups": ["*"]}),
        ]
    )
    pipe = build_pipeline(retriever_class(document_store=store))
    question = "What does grade 5 pay?"
    for user in (Subject("Bob", groups=["engineering"]), Subject("Alice", groups=["hr"])):
        result = pipe.run(
            {
                "search": {"query": question, "query_embedding": [1.0, 0.0], "subject": user},
                "prompt": {"question": question},
            }
        )
        print(type(store).__name__, user.id, result["prompt"]["prompt"])


demo(InMemoryDocumentStore(), InMemoryEmbeddingRetriever)
demo(QdrantDocumentStore(location=":memory:", embedding_dim=2, progress_bar=False), QdrantEmbeddingRetriever)
```

```text
InMemoryDocumentStore Bob What does grade 5 pay? Ask HR about pay bands.
InMemoryDocumentStore Alice What does grade 5 pay? Grade 5 pays $90k.
QdrantDocumentStore Bob What does grade 5 pay? Ask HR about pay bands.
QdrantDocumentStore Alice What does grade 5 pay? Grade 5 pays $90k.
```

Use the same embedding model for queries and documents. Connect
`embedder.embedding` to `search.query_embedding` or pass an `embed` function to
`HaystackEmbeddingBackend`. A supplied vector takes precedence.

The adapter calls the retriever's synchronous `run(query_embedding=..., top_k=...)`.
It expects scored text documents in best-first order with unique, stable IDs and trusted
metadata. Async pipelines run this search in a worker thread. Ensure the client is safe
to use there. The adapter supports post-filtering only. Wardowl may request more candidates
than the final `top_k` and search again up to `max_candidates`. Monitor `complete` for shortfalls
and measure recall for users with limited access, especially if the store caps results.

## The subject is a run input

One pipeline serves every user: the application passes the authenticated user as `subject` on
each run, as a wardowl `Subject` or a function that returns one, and the component refuses to run
with anything else. Build it from your session, the user id and groups your identity provider
vouches for, never from the request body or from a model's output
([security model](../security.md#the-subject-must-come-from-authentication)).

The `subject` input accepts any type, so that a value a model sends for it stays plain JSON (see
below). A component output typed `Subject` connects to it. Name the sockets when you connect to the
component, as in `pipeline.connect("embedder.embedding", "retriever.query_embedding")`: a
connection by component name alone is ambiguous.

## In an agent

An agent's model fills in the inputs of the tools it calls, so it must never be able to fill in
`subject`. `ComponentTool` leaves `WardowlRetriever`'s `subject` out of the tool's parameters,
because the input's type includes a function. Haystack still passes on any argument a model sends,
even one the tool does not offer, and in an agent a model's value wins over the state's. Such a
value reaches the component as the JSON it is, never as a `Subject`, so the call fails with nothing
retrieved.

Give the tool the subject from the agent's state:

```python
from haystack.components.agents import Agent
from haystack.tools import ComponentTool

from wardowl import Subject
from wardowl.haystack import WardowlRetriever

search = ComponentTool(
    component=WardowlRetriever(PermissionedRetriever(backend, authorizer)),
    name="search_documents",
    description="Search the company documents the current user may read.",
    inputs_from_state={"subject": "subject"},
)
agent = Agent(chat_generator=chat_generator, tools=[search], state_schema={"subject": {"type": Subject}})

result = agent.run(messages=messages, subject=subject)  # the authenticated user, from your session
```

`inputs_from_state` maps a key of the agent's state to a tool input, the state key first: here the
state's `subject` fills the component's `subject`. The key must be declared in `state_schema`, and
`agent.run(..., subject=...)` sets it for that run.

The model fills in the tool's other inputs: `query`, `top_k` and `query_embedding`. None of them
changes whose permissions apply, and a `query_embedding` the model makes up is searched like any
vector, under the same filter and checks. `top_k`, though, is bounded only by the retriever's
`max_candidates` (1,000 by default; a larger value raises `ValueError`), so a model can pull far
more documents into its context than you planned. To cap it, give the tool its own
`PermissionedRetriever` with a smaller `max_candidates`, which also bounds how far post-filtering
searches.

To get the documents the agent found back with its answer, for citations, send the tool's
`documents` output to the state with `outputs_to_state`:

```python
from haystack import Document

search = ComponentTool(
    component=WardowlRetriever(PermissionedRetriever(backend, authorizer)),
    name="search_documents",
    description="Search the company documents the current user may read.",
    inputs_from_state={"subject": "subject"},
    outputs_to_state={"documents": {"source": "documents"}},
)
agent = Agent(
    chat_generator=chat_generator,
    tools=[search],
    state_schema={"subject": {"type": Subject}, "documents": {"type": list[Document]}},
)

result = agent.run(messages=messages, subject=subject)
documents = result["documents"]  # what the tool returned, as Haystack Documents
```

### `BoundWardowlRetriever`

`BoundWardowlRetriever` takes the subject from a function instead and has no `subject` input at
all, for when your web layer sets the user in a contextvar for each request:

```python
import contextvars

from haystack.tools import ComponentTool

from wardowl.haystack import BoundWardowlRetriever

current_subject = contextvars.ContextVar("current_subject")  # your web layer sets it per request

search = ComponentTool(
    component=BoundWardowlRetriever(PermissionedRetriever(backend, authorizer), current_subject.get),
    name="search_documents",
    description="Search the company documents the current user may read.",
)
```

The function is called on every run, in the run's thread (or its task, for `run_async`), so a
contextvar the web layer set for the request is what it reads. A function that raises, as
`current_subject.get` does when no request set it, or that returns anything but a `Subject`, stops
the run with nothing returned.

## Inputs and outputs

| | Name | Meaning |
|---|---|---|
| Input | `query` | The question to search for |
| Input | `subject` | The authenticated user: a `wardowl.Subject`, or a function returning one; `WardowlRetriever` only |
| Input | `top_k` | Optional; overrides the component's `top_k` for this run |
| Input | `query_embedding` | Optional; a vector to search with instead of embedding `query` (connect a text embedder's `embedding`). `query` may then be empty. See [Your own vectors](../vectors.md) |
| Output | `documents` | Haystack `Document`s: the chunk id, text and score, best first, with the metadata keys named in `metadata_fields` |
| Output | `complete` | False when wardowl knows results may be missing (see [concepts](../concepts.md)) |

`run_async` has the same inputs and outputs, for `Pipeline.run_async`. Any failure of the
permission service raises `AuthorizationError`, so the pipeline stops rather than generating from
unfiltered documents. As a tool, the failure reaches the model: an `Agent` shows a tool's error to
it. The error's message is therefore written by wardowl ("authorizer failed", for example), and the
text of the exception behind it, which can name hosts or credentials, stays in its `__cause__`, for
your logs. Some messages name a resource or subject id, or carry a permission service's own error
field ([threat model](../threat-model.md), T12).

## Metadata

Documents carry no metadata unless you name it, as in
`WardowlRetriever(retriever, metadata_fields=["title", "source"])`. Permission fields such as
`allowed_users`, `allowed_groups` and `tenant` say who may read what, and documents reach the model,
the prompt and any trace of them, so leave those out.

The components hold live connections to your vector store and permission service, so a pipeline
that contains one cannot be serialized to YAML; build the pipeline in code.
