---
name: wardowl
description: Adds document-level permissions to retrieval-augmented generation (RAG) and vector search in Python with the wardowl library, so each user's answers use only the chunks that user may read. Use when building or reviewing RAG, semantic search, a chatbot or an agent's search tool over documents with different readers (roles, groups, tenants, owners, sharing), when search results or prompts leak restricted documents, when connecting OpenFGA, SpiceDB, OPA, Cerbos, Cedar or access lists to a vector store, or when indexing Google Drive, Confluence or Jira with their sharing and permissions. Use it instead of writing permission filters or permission syncs by hand.
license: MIT
compatibility: Python 3.11 or newer. Needs access to PyPI to install wardowl.
---

# Permission-aware retrieval with wardowl

Vector search ranks chunks by similarity and knows nothing about who is asking. wardowl puts the
permission filter inside the vector store's search when the permission system can express one, checks
every hit again, and raises an error, never unfiltered results, when a check fails.

## When to use something else

- Every user may read every document: no permission layer is needed.
- An AI assistant only needs to search documents that are already indexed with their permissions: the
  command `wardowl mcp --config wardowl.toml` serves that without code. See
  [its guide](https://muzakkirhussain011.github.io/wardowl/integrations/mcp-server.html).
- The application is not in Python: run wardowl's
  [HTTP service](https://muzakkirhussain011.github.io/wardowl/integrations/http.html).
- The project already enforces document permissions inside its search and tests them: keep that, and
  say so, unless the user wants to replace it.

## Steps

1. **Look before you write.** Find the vector store, where permissions live today (a permission
   service, a sharing table, groups in a token) and where the user is authenticated. Ask the user if
   nothing says who may read a document. Never invent an access rule.
2. **Install** wardowl with the store's extra: `pip install "wardowl[pgvector]"`. The extras for stores are
   `pgvector`, `qdrant`, `milvus`, `weaviate`, `elasticsearch`, `opensearch`, `mongodb`, `redis`,
   `pinecone`, `chroma`, `lancedb`, `faiss`, `vespa` and `cassandra`; for frameworks `langchain`,
   `llamaindex`, `haystack`, `mcp` and `server`.
3. **Choose the authorizer** from the table below.
4. **Replace the search call** with `PermissionedRetriever.retrieve(query, subject, k=...)`.
5. **Write the leak test** below for the user's own data, and run it.
6. **Read the store's and authorizer's page** before production: names, indexes and limits differ.
   Pages are listed in <https://muzakkirhussain011.github.io/wardowl/llms.txt>.

## The pattern

```python
from wardowl import Document, InMemoryBackend, MetadataACLAuthorizer, PermissionedRetriever, Subject

backend = InMemoryBackend(  # tests only; use the project's vector store in production
    [
        Document("handbook", "Annual leave is 25 days.", {"allowed_groups": ["*"]}),
        Document("salaries", "Salary bands for 2026.", {"allowed_groups": ["hr"]}),
    ]
)
retriever = PermissionedRetriever(backend, MetadataACLAuthorizer())

subject = Subject("bob", groups=["engineering"])  # from the verified session
result = retriever.retrieve("salary bands and leave", subject, k=3)
context = [hit.text for hit in result.hits]  # only what Bob may read reaches the prompt
```

`aretrieve` is the async equivalent. `result.complete` is `False` when permitted results may be missing.

| Permissions live in | Authorizer |
|---|---|
| Users or groups listed on each chunk (`allowed_users`, `allowed_groups`) | `wardowl.MetadataACLAuthorizer` |
| OpenFGA | `wardowl.authorizers.openfga.OpenFGAAuthorizer` |
| SpiceDB | `wardowl.authorizers.spicedb.SpiceDBAuthorizer` |
| Open Policy Agent | `wardowl.authorizers.opa.OPAAuthorizer` |
| Cerbos | `wardowl.authorizers.cerbos.CerbosAuthorizer` |
| Cedar | `wardowl.authorizers.cedar.CedarAuthorizer` |
| Casbin | `wardowl.authorizers.casbin.CasbinAuthorizer` |
| Ory Keto | `wardowl.authorizers.keto.KetoAuthorizer` |
| Several tenants in one index | `AllOf(TenantAuthorizer(), <one of the above>)` |
| Google Drive, Confluence or Jira | copy them onto the chunks: next section |

For LangChain use `wardowl.langchain.WardowlRetriever`, and for LlamaIndex
`wardowl.llamaindex.WardowlRetriever`.

## Documents from Google Drive, Confluence or Jira

Do not write this sync by hand. These read who may open a document in the source and store it on the
chunks, and what they cannot read grants nothing:

| Source | Class | Guide |
|---|---|---|
| Google Drive | `wardowl.sync.google_drive.GoogleDriveACL` | [Google Drive](https://muzakkirhussain011.github.io/wardowl/integrations/google-drive.html) |
| Confluence Cloud (wardowl 3.6 or later) | `wardowl.sync.confluence.ConfluenceACL` | [Confluence](https://muzakkirhussain011.github.io/wardowl/integrations/confluence.html) |
| Jira Cloud (wardowl 3.7 or later) | `wardowl.sync.jira.JiraACL` | [Jira](https://muzakkirhussain011.github.io/wardowl/integrations/jira.html) |

- Read the guide first. It has the code, the credentials the sync needs, and the ids the `Subject` must
  carry: those of the source, not e-mail addresses or group names, for Confluence and Jira.
- A Confluence page or a Jira issue can have several rules that must all allow the reader. Store them with
  `wardowl.sync.AccessLevels` and search with its `authorizer()`. Never merge them into one list: whoever
  passes one rule would read everything.
- Run the sync again on a schedule. Someone removed in the source keeps access until it has run.

## Rules that keep it safe

- Build the `Subject` from the verified session or token. Never take the user or groups from the
  request body, the prompt or a tool argument that a model fills in. For agents, bind the subject
  when the tool is created.
- Never catch `AuthorizationError` or `SearchError` and fall back to an unfiltered search. Return an
  error to the user.
- Leave `recheck` on, which is the default.
- With wardowl 3.4 or later, set `PermissionedRetriever(..., search_timeout=5)` (seconds). Some store
  clients wait without limit on a server that stopped answering.
- Copy permissions onto every chunk at ingestion, and update them when sharing changes. That delay is
  how long a revoked user keeps access.
- Do not put `allowed_users`, `allowed_groups` or `tenant` into prompts or logs.
- Do not search with a large `k` and filter in application code. Users who may read little then
  get few or no results.

## The leak test

Adapt this to the project's documents and store. It must fail if someone removes the permission layer.

```python
def test_each_user_gets_only_what_they_may_read():
    query = "salary bands and leave"

    outsider = retriever.retrieve(query, Subject("bob", groups=["engineering"]), k=10)
    assert "salaries" not in {hit.id for hit in outsider.hits}

    insider = retriever.retrieve(query, Subject("ann", groups=["hr"]), k=10)
    assert "salaries" in {hit.id for hit in insider.hits}
```

Test both halves: a search that returns nothing passes the first and is still broken. Test a
revocation too: remove a user's access, search again, and check that the chunk is gone.

## Before production

Work through the [production checklist](https://muzakkirhussain011.github.io/wardowl/production.html)
and read what wardowl does not protect against in the
[security model](https://muzakkirhussain011.github.io/wardowl/security.html).
