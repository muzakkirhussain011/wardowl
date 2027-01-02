# Confluence

Copies who may read each Confluence Cloud page onto the page's chunks, so that searches follow the
space's access and every restriction on the page and above it. Call it at ingestion, and again
whenever access changes. No extra dependency: you pass the HTTP client you already use, an
`httpx.Client` or a `requests.Session`. It needs wardowl 3.6 or later. Confluence Data Center has
another API and is not covered.

```python
import httpx

from wardowl.sync import AccessLevels
from wardowl.sync.confluence import ConfluenceACL

client = httpx.Client(auth=("indexer@example.com", api_token), timeout=30)
confluence = ConfluenceACL(client, "https://example.atlassian.net/wiki")
acl = AccessLevels(3)

levels = confluence.access(page_id)  # who may view the space, then who passes each restriction
backend.set_metadata({cid: acl.with_access(metadata, levels) for cid, metadata in chunks.items()})
```

`chunks` maps the page's chunk ids to the metadata you stored with them. `with_access` replaces the
permission fields and keeps every other key, and `set_metadata` stores the result without embedding
the chunks again ([Changing a document's permissions](../operations.md#changing-a-documents-permissions)).

Search with the authorizer the same object gives:

```python
from wardowl import PermissionedRetriever, Subject

retriever = PermissionedRetriever(backend, acl.authorizer())
subject = Subject(account_id, {*group_ids, "class:all-licensed-users"})
result = retriever.retrieve(question, subject, k=5)
```

## Why several levels

Confluence asks a reader more than one question, and all the answers must be yes. May they view the
space? Does the page's own restriction let them in? Does the restriction on each page or folder
above it? "Ann, or anyone in HR" and "anyone in Engineering" cannot be merged into one list, since
who is in HR is only known when the user signs in. So each answer is stored in fields of its own,
and a chunk is readable when every one of them allows the reader:

| Field | Holds |
|---|---|
| `allowed_users_1of3`, `allowed_groups_1of3` | the first level |
| `allowed_users_2of3`, `allowed_groups_2of3` | the second, or `"*"` when there is none |
| `allowed_users_3of3`, `allowed_groups_3of3` | the third, or `"*"` when there is none |
| `allowed_users`, `allowed_groups` | always empty |

- **The filter is exact**, so searches pre-filter as with one pair of fields. On stores that index
  fields by name, index `acl.fields`: on Qdrant, for example, pass
  `keyword_fields=acl.fields` to `create_collection`.
- **A plain `MetadataACLAuthorizer` refuses these chunks**, because the plain fields are empty: it
  could only read one level of several. To search Confluence pages next to documents that have one
  pair of fields, such as [Google Drive](google-drive.md) files, combine the two:
  `AnyOf(MetadataACLAuthorizer(), acl.authorizer())`.
- **The number of levels is part of the field names.** Chunks written with `AccessLevels(3)` are
  readable by nobody through `AccessLevels(2)`, or the other way round, until they are synced again.
  Without that, lowering the number would leave a restriction unread.

### How many levels to keep

The space is one level, and each restricted item from the page up is another. Levels that change
nothing are left out before they are stored: a level that names everybody another one names, and
all but one of the levels that name only users. Three is therefore enough for a page under two
restrictions that differ.

When a page needs more, the levels with the most names in common are merged into the names they
share. That never lets in a reader whom Confluence keeps out, but it can keep out one whom it lets
in. `acl.fits(levels)` says whether a page is affected, so count them during the first sync, and
raise the number if there are any:

```python
too_deep = [page_id for page_id, levels in confluence.access_many(page_ids).items() if not acl.fits(levels)]
```

### What several levels cost

The store compares the reader with every level of a chunk, so a search takes longer than with one rule.
Median latency and recall@10 on 200,000 passages of real text, where readers could see 17%:

| | One list of groups, without the restrictions | `AccessLevels(3)` | `AccessLevels(5)` |
|---|---|---|---|
| PostgreSQL, pgvector's defaults | 5.3 ms, 0.88 | 11.2 ms, 0.88 | 16.2 ms, 0.88 |
| Qdrant, wardowl's defaults | 9.0 ms, 0.98 | 24.6 ms, 0.99 | 32.7 ms, 0.99 |

Each space held one topic, 15% of the pages were restricted once and 5% twice. No reader was returned
a chunk they may not see
([script and results](https://github.com/muzakkirhussain011/wardowl/tree/main/validation), V17). On
Qdrant, keep ACORN on if you pass your own `search_params`
([why](qdrant.md#permission-filters-and-recall)): on vectors that are hard to search, Qdrant's own
defaults found only 14% of the right chunks with levels.

## How Confluence access maps onto subjects

| In Confluence | Gives | A `Subject` matches when |
|---|---|---|
| A user | the Atlassian account id | its id is that account id |
| A group or a team | the group's id, not its name | its `groups` list the id |
| All Confluence users | `"class:all-licensed-users"` | its `groups` list it |
| All Confluence admins | `"class:all-product-admins"` | its `groups` list it |
| Anonymous users | nothing, or everyone with `anonymous=True` | |

A space's access comes from its roles, from the permissions given one by one before roles existed,
or from both while a site moves from one to the other. `ConfluenceACL` asks the site which of the
three applies. A role counts when its permissions include viewing the space.

**Groups.** Confluence gives a user's groups, with their ids, in one call:

```python
def confluence_groups(account_id):
    found, start = set(), 0
    while True:
        response = client.get(
            "https://example.atlassian.net/wiki/rest/api/user/memberof",
            params={"accountId": account_id, "start": start, "limit": 200},
        )
        response.raise_for_status()
        page = response.json()["results"]
        if not page:
            return found
        found.update(group["id"] for group in page)
        start += len(page)
```

Read them when the user signs in. The chunks need no update when someone joins or leaves a group.

**From a sign-in to the account.** `AtlassianPeople` finds the account of a verified email address, and
its groups, licence and classes of users, and keeps them for five minutes. `MappedAuthorizer` then
decides under that account:

```python
import httpx
from wardowl import AnyOf, MappedAuthorizer, MetadataACLAuthorizer
from wardowl.sync.atlassian import AtlassianPeople

admin = httpx.Client(headers={"Authorization": f"Bearer {organization_api_key}"})
people = AtlassianPeople(client, "https://example.atlassian.net", admin, organization_id)


def reader(subject):
    account = people.account(subject.attributes.get("email", ""))
    return None if account is None else people.in_confluence(account)


confluence = MappedAuthorizer(reader, AccessLevels(3).authorizer(), max_staleness=people.max_age)
authorizer = AnyOf(MetadataACLAuthorizer(), confluence)  # your other documents, and Confluence's
```

Whoever controls the address reads what the account may read, so pass only an address that your identity
provider has verified. `OIDCAuthenticator(..., email_claim="email")` puts it into the subject only then.
Without an address nobody is found, and the search covers your other documents.
If you index Jira too, give it another count of levels: the metadata fields are named after the count.
[`wardowl mcp`](mcp-server.md#confluence-and-jira) does all of this from its configuration file.

**Classes of users.** `"class:all-licensed-users"` is how a space is opened to all Confluence users.
Your application gives it to the subjects it applies to. Leave it out for
[guests](https://support.atlassian.com/confluence-cloud/docs/what-can-guests-see-and-do-on-confluence/),
who are assigned one space each: Atlassian's documentation does not say whether that class includes
them. `ConfluenceACL(client, url, class_prefix="class/")` changes the prefix, for
[OpenFGA](openfga.md#the-model), which accepts no `:` in a group name.

**Access to the site.** A page's levels do not say whether a user may use Confluence at all. Someone
who lost access to the site can still be named on a page. Give a subject its account id and groups
only while the user has access to Confluence.

## What grants nothing

Skipping a grant fails closed: the page is readable by fewer people, never more.

- **Entries on a page that is open to view.** Confluence keeps the people a page was shared with
  after its restriction is lifted. They count only while viewing is restricted.
- **Access to a page without access to its space.** Confluence requires both.
- **Restrictions on editing.** They do not change who may read.
- **Anonymous access**, unless you pass `anonymous=True`. It lets every subject read the space. A
  site can also switch anonymous access off as a whole, and the space's own settings do not say so.
- **What space and site administrators could do.** An administrator can lift a restriction, but does
  not see the page until then.
- **Public links** to a page.
- **Old permissions on a site that uses roles alone.**
- **Principals, roles, restriction states and kinds of parent that this version does not know.**

Drafts and content in the trash are readable by nobody. So is a page when anything above it cannot
be read. Pages migrated from Data Center can still name a parent that
[no longer exists](https://community.developer.atlassian.com/t/confluence-rest-api-reports-parent-id-but-parent-page-doesnt-exist-known-behavior/86428),
which looks the same as one that is hidden: move such a page to another parent in Confluence.
`access` returns `(Access(),)` for each of them, so list those after the first sync. Archived pages
keep their readers.

Attachments and comments are read by whoever reads the content they are on: pass that content's id.
For a blog post, whiteboard or database, pass its kind: `confluence.access(post_id, "blogpost")`.

## Credentials

Use the identity your ingestion already reads the pages with. It must see every page you index and
everything above it. Confluence answers 404 both for a page that is gone and for one the identity
may not see, and the page is then readable by nobody: `access` returns `(Access(),)`, and writing
that to the chunks revokes every grant. Restricted pages must therefore let the indexing identity
in, by name or through a group.

With OAuth, `base_url` is `https://api.atlassian.com/ex/confluence/<cloud id>/wiki`, and the scopes
are `read:configuration:confluence`, `read:space:confluence`, `read:space.permission:confluence`,
`read:page:confluence`, `read:folder:confluence`, `read:whiteboard:confluence`,
`read:database:confluence` and `read:embed:confluence`.

Any other error, such as a rate limit (429), a server error (5xx) or lost credentials (401), is
raised, with a note naming the page. A page whose access could not be read keeps the permissions it
had until a later sync succeeds. A 404 for the site's own settings is raised as well: with a wrong
address, every page would otherwise look deleted.

## Keeping permissions current

Reading one page takes a request for the page, one for its restriction and, when it is restricted,
one for who is on it, and the same again for each item above it. `access_many` reads each space and
each item above several pages once, so a whole space takes a little over two requests a page:

```python
from itertools import batched  # Python 3.12

for batch in batched(page_ids, 200):
    for page_id, levels in confluence.access_many(batch).items():
        backend.set_metadata({cid: acl.with_access(md, levels) for cid, md in chunks(page_id).items()})
```

Everything in one call is read after the call starts, so a change made before it is always seen.
Keep the batches small enough to repeat after an error.

The answer takes several requests. If a page is closed and the page above it is opened while they
run, the levels can mix old and new and let in somebody whom neither did, until the next call. Where that matters,
call twice and store the levels only if both answers are equal, as [`wardowl sync`](sync-command.md) does.

Confluence has no changes feed like Drive's, and Atlassian does not document that a change of access
alters a page's version, so a sync that looks only for edited pages can miss one. Sync every page on
a schedule. For faster updates, a Forge app can also listen to
[Confluence's events](https://developer.atlassian.com/platform/forge/events-reference/confluence/):

| Event | Sync |
|---|---|
| `avi:confluence:permissions_updated:page`, and the same for `blogpost`, `whiteboard`, `database` and `folder` | the item and everything below it |
| `avi:confluence:moved:page`, and the same for `whiteboard`, `database`, `embed` and `folder` | the item and everything below it |
| `avi:confluence:permissions_updated:space:V2` | the whole space |

`GET /pages/{id}/descendants` lists what is below a page. Until a change is synced, the chunks keep
their old permissions: sync often enough that this window is acceptable, and keep the schedule even
with events, since one that is lost would otherwise never be made up for.

Check that each write reached the chunks, and let only one writer at a time work on a page. Both are
described for Google Drive, and nothing about them is different here:
[Checking that a sync reached the chunks](google-drive.md#checking-that-a-sync-reached-the-chunks)
and [One writer at a time for each file](google-drive.md#one-writer-at-a-time-for-each-file). Do not
use the page's version number as the revision there: it may stay the same when access changes.

## Checking the mapping

The connector was compared with a live Confluence Cloud site on 2027-01-01: 1,632 answers for an
administrator and a second user, without a difference ([results](../validation.md)). The pages, blog
posts, folders, whiteboards and databases had random restrictions, up to five levels deep, and between
rounds groups, restrictions, space access and places in the tree changed. Not covered there: a site that
does not use roles for space access yet, anonymous access, guests, Smart Links, and content in the
trash. Those rest on tests with a model of a site, which answers in the shapes Atlassian documents.

[`confluence_live.py`](https://github.com/muzakkirhussain011/wardowl/blob/main/validation/confluence_live.py)
repeats the comparison on a test site of yours. It creates spaces, groups and pages and deletes them
again, so do not point it at a site people work on.

Your own site may be set up differently, so compare a few answers there too.
`POST /wiki/rest/api/content/{id}/permission/check` says whether a user may read a page, counting
access to the site, to the space and every restriction. It needs a Confluence administrator:

```python
from wardowl import Hit

body = {"subject": {"type": "user", "identifier": account_id}, "operation": "read"}
response = client.post(f"https://example.atlassian.net/wiki/rest/api/content/{page_id}/permission/check", json=body)
response.raise_for_status()

hit = Hit(page_id, "", 1.0, acl.with_access({}, confluence.access(page_id)))
assert acl.authorizer().check(subject, [hit]) == [response.json()["hasPermission"]]
```

Try pages of each kind you index: open, restricted, below a restricted page or folder, and in a space
that only some groups may view, each with a user who may read it and one who may not.
