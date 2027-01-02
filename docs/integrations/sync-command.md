# Fill the store from Confluence and Jira

`wardowl sync` copies the pages, blog posts and issues of the spaces and projects you name into the store
that [`wardowl mcp`](mcp-server.md) searches, each with the permissions it has in Confluence or Jira. No code
is needed. Confluence Cloud and Jira Cloud only.

Both commands read the same file. `[store]`, `[embedding]` and `[atlassian]` mean
[what they mean there](mcp-server.md#confluence-and-jira). One table is new:

```toml
[sync]
state = "/var/lib/wardowl/sync.state"
spaces = ["HR", "ENG"]
projects = ["OPS"]
```

```bash
wardowl sync --config wardowl.toml --check   # asks each side once and stores nothing
wardowl sync --config wardowl.toml           # one pass
```

The first pass creates the collection, table or index, and stores everything. Each later pass stores what
changed: a new text, new permissions, a page that is gone. Run it as often as a change may take to arrive, with
cron, a Kubernetes CronJob or a systemd timer:

```text
*/10 * * * *  wardowl sync --config /etc/wardowl/wardowl.toml
```

A second pass that starts while one is running ends at once with an error and changes nothing.

## Try it on your own machine

This example uses Qdrant and a local [Ollama](https://ollama.com) with the model `nomic-embed-text`, so the texts
stay on your machine. Save this as `wardowl.toml`, with your site, your address, and a space and a project of yours:

```toml
[store]
kind = "qdrant"
url = "http://localhost:6333"
collection = "knowledge"

[embedding]
url = "http://localhost:11434/v1/embeddings"
model = "nomic-embed-text"

[atlassian]
site = "https://example.atlassian.net"
user = "ann@example.com"
token = { env = "ATLASSIAN_TOKEN" }
organization = "3f6b1c2d-example"
organization_key = { env = "ATLASSIAN_ORGANIZATION_KEY" }
confluence_levels = 3
jira_levels = 2

[sync]
state = "sync.state"
spaces = ["ENG"]
projects = ["OPS"]

[permissions]
kind = "chunks"

[identity]
kind = "fixed"
user = "ann"
email = "ann@example.com"
```

Put your account's API token and the organization's API key into the two environment variables that the file names.
[The server's page](mcp-server.md#confluence-and-jira) says where each comes from and which rights it needs. Then:

```bash
pip install "wardowl[mcp,qdrant]"
wardowl sync --config wardowl.toml --check
wardowl sync --config wardowl.toml
wardowl mcp --config wardowl.toml --check
```

The third command says how many pages and issues it wrote. The last one starts nothing: it searches once and says what
would be served. Now [connect your assistant](mcp-server.md#try-it-on-your-own-machine) to the same file. It finds
what `ann@example.com` may read in Confluence and Jira, and nothing else. Before colleagues use it, replace `[identity]`
so that each of them [signs in](mcp-server.md#for-a-company-over-http).

## What is copied

- **Pages and blog posts** of the named spaces, and **issues** of the named projects: title, text, tables,
  lists and code. `comments = true` adds the comments on issues, each in chunks of its own, because Jira can
  show a comment to fewer people than the issue.
- **Not** attachments, whiteboards, databases, comments in Confluence, or an issue's other fields.
- **Not what a macro or a link fetches from elsewhere**, such as an included page or a list of issues. Such a
  part comes from another page with readers of its own, so copying it here would show it to this page's readers.
  The text that is written inside a macro, such as a panel, is copied, unless the page hides it (a hidden excerpt).
- **Only what the account in `[atlassian]` may see.** It needs to read each page you want to find. A page that is
  closed to it is not copied, and is removed if it was copied before, since nobody can then say who may read it.

## What you can rely on

- **A text is stored only with permissions it had.** The permissions of a page take several requests to read, and
  the page can change in between. So they are read before the text and again after it. Unless both readings are the
  same, the page is read again, at most three times, and then left for the next pass with what was stored before.
- **A page under more rules than `confluence_levels` holds is stored for fewer people than may read it**, never for more.
  The command names such pages in every pass, and the number that would be enough. Raise it in the file, run the command
  again and restart `wardowl mcp`. [Confluence's page](confluence.md#how-many-levels-to-keep) says how rules are counted.
- **Between two passes the store is as old as the last one.** Somebody who loses access to a page in Confluence still
  finds it until the next pass has run. Leaving a group counts sooner, after `remember` seconds, because groups are
  looked up during the search.
- **An edit made seconds before a pass can wait for the next one.** Confluence's list of pages was up to three seconds
  behind when we measured it. The text itself is read from the page, never from the list.
- **After an error nothing is removed.** A list that could not be read to its end ends the pass. An error about one
  page leaves that page as it was, and the next pass tries again.
- **After a crash the next pass finishes the work.** The state file lists every chunk before it is stored.

## The state file

It is the only record of which chunks belong to which page: keep it on a disk that survives the job, such as a
volume, and give each collection one of its own. It holds ids and version numbers, no titles and no texts.
If the number of chunks in the store does not fit it, because the file is lost, an old copy was put back or another
program wrote to the collection, the command refuses to run. Then start again with a new collection and a new file.

## Settings of `[sync]`

| Setting | What it is |
| --- | --- |
| `state` | The path of the state file. Its folder must exist |
| `spaces` | The keys of the spaces to copy. Needs `confluence_levels` in `[atlassian]` |
| `projects` | The keys of the projects to copy. Needs `jira_levels` in `[atlassian]` |
| `comments` | Copy comments on issues too (`false`). It takes one more request for each issue in each pass |
| `chunk_size` | The most characters in a chunk, the page's title included (1200) |
| `timeout` | Seconds for one request (30) |

Taking a space or project out of the list removes its chunks in the next pass. Another embedding model or another
`chunk_size` writes everything again. A model whose vectors have another length needs a new collection and a new state
file, because a collection holds vectors of one length.

## The exit code

| Code | Meaning |
| --- | --- |
| 0 | Everything was read and stored |
| 1 | Something is left: the output names the ids, and the next pass tries them again |
| 2 | The file, the store or the state file has to be changed first |

The output holds ids and numbers only, no titles, names or addresses. Alert on any code but 0: as long as passes fail,
changed permissions do not arrive.
