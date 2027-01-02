# Ready-to-run MCP server

`wardowl mcp` serves a search tool to AI assistants from a configuration file, without any Python to
write. It returns only what the person asking may read. It needs wardowl 3.8.0 or later, and 3.8.1 or
later for people to [sign in](#let-people-sign-in) over HTTP.

Use it when your documents are in Qdrant, PostgreSQL with pgvector, Elasticsearch, OpenSearch or
Chroma, and who may read them is stored with them or kept in OpenFGA. For anything else, build the
same server in a few lines with [`add_search_tool`](mcp.md).

## Try it on your own machine

This example uses Qdrant and a local [Ollama](https://ollama.com) with the model `nomic-embed-text`, so
nothing leaves your machine. Put two documents in Qdrant, one of them for the group `hr` only:

```python
import httpx
from qdrant_client import QdrantClient

from wardowl import Document
from wardowl.backends.qdrant import QdrantBackend, create_collection


def embed(text):
    body = {"model": "nomic-embed-text", "input": text}
    answer = httpx.post("http://localhost:11434/v1/embeddings", json=body, timeout=60)
    return answer.raise_for_status().json()["data"][0]["embedding"]


client = QdrantClient(url="http://localhost:6333")
create_collection(client, "docs", dim=768)
QdrantBackend(client, "docs", embed).add(
    [
        Document("handbook", "Annual leave is 25 days.", {"allowed_groups": ["*"]}),
        Document("bands", "Salary bands for 2027.", {"allowed_groups": ["hr"]}),
    ]
)
```

Save this as `wardowl.toml`:

```toml
[store]
kind = "qdrant"
url = "http://localhost:6333"
collection = "docs"

[embedding]
url = "http://localhost:11434/v1/embeddings"
model = "nomic-embed-text"

[permissions]
kind = "chunks"

[identity]
kind = "fixed"
user = "ann"
groups = ["engineering"]
```

Then check it. `--check` reads the file, searches once as a user nobody has given anything, says what
would be served, and stops:

```bash
pip install "wardowl[mcp,qdrant]"
wardowl mcp --config wardowl.toml --check
```

Most assistants start such a server from a JSON file of their own. With
[uv](https://docs.astral.sh/uv/) installed, this is all it needs:

```json
{
  "mcpServers": {
    "knowledge": {
      "command": "uvx",
      "args": ["--from", "wardowl[mcp,qdrant]", "wardowl", "mcp", "--config", "/home/ann/wardowl.toml"]
    }
  }
}
```

Asked about salaries, the assistant gets the handbook and not the salary bands. Add `"hr"` to the
groups, restart it, and it gets both.

`fixed` gives one named person's access to whoever can start the program or edit its file. It suits
your own machine and documents you may read anyway. For anybody else, use a token, as below.

## For a company, over HTTP

One server answers everybody. Each request carries the user's own access token from your identity
provider, and the search runs with that person's permissions:

```toml
[store]
kind = "pgvector"
dsn = { env = "DATABASE_URL" }
table = "wardowl_chunks"

[embedding]
url = "https://api.openai.com/v1/embeddings"
model = "text-embedding-3-small"
api_key = { env = "OPENAI_API_KEY" }

[permissions]
kind = "chunks"

[identity]
kind = "oidc"
issuer = "https://login.example.com/realms/acme"
audience = "knowledge"
jwks_url = "https://login.example.com/realms/acme/protocol/openid-connect/certs"
scopes = ["knowledge"]

[server]
transport = "http"
public_url = "https://knowledge.example.com/mcp"
```

```bash
pip install "wardowl[mcp,server,pgvector]" "psycopg[binary]"
wardowl mcp --config wardowl.toml
```

- **TLS.** The command serves plain HTTP on `127.0.0.1:8000`. Put it behind a proxy that holds the
  certificate for `public_url`. In a container, set `host = "0.0.0.0"`.
- **Host names.** A request is answered only if its `Host` header names `public_url`'s host, or `host`
  and `port`. Let the proxy pass the header on. Requests from a web page (with an `Origin` header)
  are refused.
- **Tokens.** Signature, issuer, audience and times are checked on every request, as in the
  [HTTP service](http.md#mapping-a-real-providers-tokens). Without a good token the answer is 401, and
  nothing is searched. A group change applies with the next token the provider issues.
- **Several servers** behind one address work without sticky sessions: no state is kept between
  requests.

### Let people sign in

An assistant is given the server's address and the id of an application you registered with your identity
provider. It finds the rest itself: without a token the server answers 401 and says where to sign in and
which `scopes` to ask for. The assistant then opens the provider's own login page in the browser.

In Keycloak (tested with 26.8):

1. Under *Client scopes*, create `knowledge`. Add an *Audience* mapper with the custom audience
   `knowledge`, and a *Group Membership* mapper with the claim name `groups`, both for the access token.
   [Which ids and groups the token holds](http.md#mapping-a-real-providers-tokens) decides what your
   permissions must name.
2. Under *Clients*, create `assistant` with client authentication off, the standard flow on, and S256 as
   the PKCE method. Allow the redirect URIs `http://localhost/*` and `http://127.0.0.1/*`, where an
   assistant on the person's own machine waits for the answer.
3. Add the client scope `knowledge` to that client, as optional or default.

For example, [Claude Code](https://code.claude.com/docs/en/mcp) signs in with:

```bash
claude mcp add --transport http --client-id assistant --callback-port 8080 knowledge https://knowledge.example.com/mcp
claude mcp login knowledge
```

An assistant that only starts its servers as programs reaches this one through
[mcp-remote](https://github.com/geelen/mcp-remote):

```json
{
  "mcpServers": {
    "knowledge": {
      "command": "npx",
      "args": [
        "-y", "mcp-remote", "https://knowledge.example.com/mcp", "3334",
        "--static-oauth-client-info", "{\"client_id\": \"assistant\"}"
      ]
    }
  }
}
```

Others ask for the address and the client id in their own settings.

- **Register the application yourself**, as above. Keycloak refuses one that tries to register itself,
  unless you change its policy for that, and other providers have no such registration at all.
- **`scopes` is what an assistant asks for, not a check.** What lets a token in is its signature, issuer,
  audience and times. Left out, it is `openid`, which is enough if the provider puts the audience and
  the groups into every token of that application.
- **Someone who leaves a group or the company** keeps the access in their current token until it expires.
  Keep access tokens short, a few minutes: the assistant renews them by itself.
- **Microsoft Entra ID** wants the scope's full name, such as `scopes = ["api://<application id>/search"]`, and in
  its version 2.0 tokens the audience is the API's client id. This follows Microsoft's documentation; we
  have not tested a sign-in with Entra ID.

### Confluence and Jira

The [Confluence](confluence.md) and [Jira](jira.md) syncs name readers by their Atlassian account, which
no sign-in token contains. With a table `[atlassian]` the command finds the account by the person's email
address, and searches those chunks with that account's groups:

```toml
[atlassian]
site = "https://example.atlassian.net"
user = "indexer@example.com"
token = { env = "ATLASSIAN_TOKEN" }
organization = "3f6b1c2d-example"
organization_key = { env = "ATLASSIAN_ORGANIZATION_KEY" }
confluence_levels = 3
jira_levels = 2
```

- **Levels** are the counts you gave `AccessLevels` when you wrote the chunks. Name only the products you
  index. The two counts must differ: the metadata fields are named after the count, so with one count
  Jira's readers could not be told from Confluence's. If you wrote both with one count, sync one of them
  again with another before you start the command, also when you name only one product here: the command
  cannot see whose chunks the fields belong to.
- **`user` and `token`** are an account of the site and its
  [API token](https://support.atlassian.com/atlassian-account/docs/manage-api-tokens-for-your-atlassian-account/).
  The account needs Jira's global permission *Browse users and groups*, and access to each product you
  name.
- **`organization` and `organization_key`** are the id and an
  [API key](https://support.atlassian.com/organization-administration/docs/manage-an-organization-with-the-admin-apis/)
  of your Atlassian organization, on any plan. An organization admin creates the key, with the scope
  `read:directories:admin`. It lasts a year at most: when it has expired, searches end with an error.
  The site itself cannot be asked who has an address: it shows an address only if its owner made it
  public.
- **The token must carry a verified address**: the claim `email`, and `email_verified` with the value
  true. Without them the person still searches everything `[permissions]` allows, and nothing from
  Confluence or Jira. Some providers never send `email_verified`. `require_verified_email = false` then
  accepts the address as it is, unless the token itself says that it is not verified. Set it only if nobody
  but your administrators can change an address at the provider: whoever can enter a colleague's address
  there would read what that colleague may read.
- **Another claim**, such as `email_claim = "upn"`, needs `require_verified_email = false` as well, since
  `email_verified` speaks of the claim `email` alone. The same condition holds: people must not be able to
  choose what that claim says about them.
- **Who is found.** One active account with exactly that address, which Atlassian has verified or your
  organization manages. If two accounts have it, neither is used. Guests in Confluence, and people
  without access to a product, read nothing from it.
- **Changes at Atlassian**, such as leaving a group, count after at most `remember` seconds (300).
- **If Atlassian does not answer**, the search ends with an error, also for other content.

`[permissions]` and its tenants still hold for everything else. A chunk from Confluence or Jira is found
when its levels let the account in, or when `[permissions]` allows it. With `tenant = true` it also needs
the reader's tenant. With `kind = "openfga"`, no page or issue may therefore share its `doc_id` with one of
your OpenFGA documents: whoever may read that document would read the page.

## For one signed-in person, over stdio

When a desktop program starts the server for a signed-in user, it can pass the user's token in an
environment variable:

```toml
[identity]
kind = "oidc"
issuer = "https://login.example.com/realms/acme"
audience = "knowledge"
jwks_url = "https://login.example.com/realms/acme/protocol/openid-connect/certs"
token = { env = "KNOWLEDGE_TOKEN" }
```

The token is checked at the start, and again for every search. Once it has expired, every search fails
and returns nothing, until the program is started with a new one. MCP clients pass on only the
environment variables that their own configuration names.

## Settings

A value may be written in the file, or taken from the environment with `{ env = "NAME" }`. A secret
(marked below) is accepted only from the environment. Addresses must use https, except for this
machine. `allow_insecure = true` accepts http to another machine, where the table below has it: set it
only if you trust the network in between.

`[store]`, where `kind` is one of:

| `kind` | Settings | Extra |
|---|---|---|
| `qdrant` | `url`, `collection`, `api_key` (secret), `content_key`, `metadata_key`, `vector_name`, `allow_insecure` | `qdrant` |
| `pgvector` | `dsn` (secret), `table` (`wardowl_chunks`), `connections` (4) | `pgvector` |
| `elasticsearch` | `url`, `index`, `api_key` (secret), `allow_insecure` | `elasticsearch` |
| `opensearch` | `url`, `index`, `user`, `password` (secret), `allow_insecure` | `opensearch` |
| `chroma` | `path` (a folder that exists), `collection` | `chroma` |

Each store must already hold your chunks, written as its own page says ([Qdrant](qdrant.md),
[pgvector](pgvector.md), [Elasticsearch and OpenSearch](elasticsearch.md), [Chroma](chroma.md)).

`[embedding]` is an endpoint that answers like OpenAI's `/v1/embeddings`, with the model your chunks were
embedded with. The text of every question goes there, so there is no default.

| Setting | Meaning |
|---|---|
| `url` | The full address, `/v1/embeddings` included |
| `model` | The model's name |
| `api_key` (secret) | Sent as a bearer token |
| `dimensions` | Asked for, if the model offers several |
| `allow_insecure` | See above |

`[permissions]`:

| Setting | Meaning |
|---|---|
| `kind` | `chunks`: who may read a chunk is in its metadata ([access lists](../concepts.md)). `openfga`: [OpenFGA](openfga.md) decides |
| `tenant` | `true` also keeps customers apart: a chunk's `tenant` must be the reader's |
| `users_field`, `groups_field` | For `chunks`: the metadata fields, `allowed_users` and `allowed_groups` |
| `url`, `store_id`, `model_id`, `token` (secret), `allow_insecure` | For `openfga`: the server, its store and, recommended, the model's id |
| `object_type`, `user_type`, `relation`, `resource_field` | For `openfga`: the model's names (`document`, `user`, `viewer`), and the metadata field that holds the document's id (`doc_id`) |
| `contextual_groups`, `consistency` | For `openfga`: whether the token's groups are sent along (`true`), and `HIGHER_CONSISTENCY` for answers that never come from OpenFGA's cache |

`[identity]`:

| Setting | Meaning |
|---|---|
| `kind` | `oidc`: the person a token names. `fixed`: one person, over stdio only |
| `issuer`, `audience`, `jwks_url` | For `oidc`: what the token must say, and where the provider publishes its keys (https only) |
| `token` (secret) | For `oidc` over stdio: the one token |
| `scopes` | For `oidc` over HTTP: what an assistant asks the provider for when a person [signs in](#let-people-sign-in) (`["openid"]`) |
| `groups_claim`, `require_groups` | The claim with the groups (`groups`), and whether a token without it is refused (`false`) |
| `tenant_claim` | With `tenant = true`: the claim that names the customer |
| `leeway` | Seconds a token's times may be off, for a clock that is a little behind (0) |
| `email_claim`, `require_verified_email` | For `oidc`, with `[atlassian]`: the claim with the address (`email`), and whether the token must say that it is verified (`true`; for another claim than `email` it must be `false`) |
| `user`, `groups`, `tenant`, `email` | For `fixed`: the person. `email` only with `[atlassian]` |

`[atlassian]` may be left out. It is for chunks with [Confluence's or Jira's permissions](#confluence-and-jira):

| Setting | Meaning |
|---|---|
| `site` | The site's address, such as `https://example.atlassian.net` |
| `user`, `token` (secret) | The account that asks, and its API token |
| `organization`, `organization_key` (secret) | The organization's id, and its API key |
| `confluence_levels`, `jira_levels` | The count given to `AccessLevels` for each product. At least one, and not the same |
| `remember` | Seconds an answer about a person is kept (300) |
| `jira_url`, `confluence_url` | For tokens with scopes: `https://api.atlassian.com/ex/jira/<cloud id>` and `https://api.atlassian.com/ex/confluence/<cloud id>/wiki` |

`[server]` may be left out:

| Setting | Meaning |
|---|---|
| `transport` | `stdio` (the default) or `http` |
| `public_url`, `host`, `port` | For `http`: the address clients use, and where to listen (`127.0.0.1`, 8000) |
| `name`, `description` | What the client and the model see |
| `limit`, `max_limit` | Passages returned when the model names no number (5), and the most it may ask for (20) |
| `metadata` | Metadata fields shown with each passage. None by default: permission fields say who may read what |
| `timeout` | Seconds a search, and each request it makes, may take (10) |

## What it refuses

The command stops with exit code 2, before it opens the store, when something about permissions or
identity is not certain:

- There is no setting that searches without permissions. A missing `[permissions]` or `[identity]` is
  an error.
- A misspelt or unknown setting is an error that names it. It is never skipped.
- `fixed` over HTTP is refused, because it would give everybody one person's access.
- A secret written into the file is refused, and no message repeats it.
- If the identity provider gives no keys at the start, the command does not start.

The model can choose the question and how many passages it wants, never whose permissions apply. A failure
ends the search with an error and no passages ([failures](mcp.md#failures)). The log, on standard error,
says which check a refused token failed, and holds no questions, tokens, groups or email addresses.

## What it does not do

- It does not load documents. Your indexing does that, and the
  [Google Drive](google-drive.md), [Confluence](confluence.md) and [Jira](jira.md) pages show how to copy
  their permissions.
- It searches by vector only. For [hybrid search](../hybrid.md), use `add_search_tool` too.
