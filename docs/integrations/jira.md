# Jira

Copies who may read each Jira Cloud issue onto the issue's chunks, so that searches follow the
project's permissions and the issue's security level, and comments shown to one group only. Call it
at ingestion, and again whenever access changes. No extra dependency: you pass the HTTP client you
already use, an `httpx.Client` or a `requests.Session`. It needs wardowl 3.7 or later. Jira Data
Center has another API and is not covered.

```python
import httpx

from wardowl.sync import AccessLevels
from wardowl.sync.jira import JiraACL

client = httpx.Client(auth=("indexer@example.com", api_token), timeout=30)
jira = JiraACL(client, "https://example.atlassian.net")
acl = AccessLevels(2)

levels = jira.access("EX-1")  # who may browse the project, then who is in the security level
backend.set_metadata({cid: acl.with_access(metadata, levels) for cid, metadata in chunks.items()})
```

`chunks` maps the issue's chunk ids to the metadata you stored with them. `with_access` replaces the
permission fields and keeps every other key, and `set_metadata` stores the result without embedding
the chunks again ([Changing a document's permissions](../operations.md#changing-a-documents-permissions)).

Search with the authorizer the same object gives:

```python
from wardowl import PermissionedRetriever, Subject

retriever = PermissionedRetriever(backend, acl.authorizer())
subject = Subject(account_id, {*group_ids, "class:logged-in"})
result = retriever.retrieve(question, subject, k=5)
```

## Why several levels

Jira asks a reader up to two questions about an issue, and both answers must be yes. May they browse
the project? And if the issue has a security level, are they a member of it? A comment can ask a
third, because its author may show it to one group or project role only. Each answer is stored in
fields of its own, and a chunk is readable when every one of them allows the reader.

An issue has at most two levels and a comment three, so `AccessLevels(2)` holds every issue exactly,
and `AccessLevels(3)` every comment too. Use one number for everything from Jira: it is part of the
field names, and chunks written with another number are readable by nobody until they are synced again.
If the same index holds Confluence pages, give those another number, such as 4. With one number for
both, someone who may use only Confluence could read issues that are open to a group they are in.
[Confluence](confluence.md#why-several-levels) describes the fields, what the filter costs, and how
to search these chunks next to documents with one pair of fields.

## Comments

The text of an issue and its comments often end up in one chunk. That is safe only for comments
every reader of the issue may see, so index a restricted comment in chunks of its own:

```python
acl = AccessLevels(3)
found = jira.comments("EX-1")  # the levels of each comment, by its id
backend.set_metadata(
    {
        cid: acl.with_access(metadata, found.get(comment_id, (Access(),)))
        for cid, (comment_id, metadata) in comment_chunks.items()
    }
)
```

`Access` comes from `wardowl.sync`, and `(Access(),)` lets in nobody. It is the right answer for a
comment missing from `found`, which was deleted or is hidden from the indexing user. Jira shows a
comment that is restricted to a group or role only to a user who is in it, so add the indexing user
to those you want to index.

Work logs can be restricted in the same way, and this connector does not read their restrictions.
Leave them out of the index, or keep only those whose `visibility` is empty.

## How Jira access maps onto subjects

Both the project's permission *Browse projects* and a security level name their holders in the same
ways:

| In Jira | Gives | A `Subject` matches when |
|---|---|---|
| A user | the Atlassian account id | its id is that account id |
| The assignee, the reporter, the project lead | that person's account id | its id is that account id |
| A user picker field | the account ids in the issue's field | its id is one of them |
| A group | the group's id, not its name | its `groups` list the id |
| A group picker field | the ids of the groups in the issue's field | its `groups` list one of them |
| A project role | the users and the groups that hold the role in this project | either matches |
| Application access, such as Jira Software | the ids of the groups that give it | its `groups` list one of them |
| Any logged in user | `"class:logged-in"` | its `groups` list it |
| Public | `"class:logged-in"`, and everyone with `anonymous=True` | its `groups` list it |

**Groups.** Jira gives a user's groups, with their ids, in one call. Read them when the user signs
in. The chunks need no update when someone joins or leaves a group:

```python
def jira_groups(account_id):
    response = client.get("https://example.atlassian.net/rest/api/3/user/groups", params={"accountId": account_id})
    response.raise_for_status()
    return {group["groupId"] for group in response.json()}
```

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
    return None if account is None else people.in_jira(account)


jira = MappedAuthorizer(reader, AccessLevels(2).authorizer(), max_staleness=people.max_age)
authorizer = AnyOf(MetadataACLAuthorizer(), jira)  # your other documents, and Jira's
```

Whoever controls the address reads what the account may read, so pass only an address that your identity
provider has verified. `OIDCAuthenticator(..., email_claim="email")` puts it into the subject only then.
Without an address nobody is found, and the search covers your other documents.
If you index Confluence too, give it another count of levels: the metadata fields are named after the count.
[`wardowl mcp`](mcp-server.md#confluence-and-jira) does all of this from its configuration file.

**Signed-in users.** `"class:logged-in"` is how a project is opened to everyone with an account on
the site. Your application gives it to the subjects it applies to.
`JiraACL(client, url, class_prefix="class/")` changes the prefix, for
[OpenFGA](openfga.md#the-model), which accepts no `:` in a group name.

**Access to the site.** An issue's levels do not say whether a user may use Jira at all. Someone who
lost access to the site can still be named on an issue. Give a subject its account id and groups
only while the user has access to Jira.

## What grants nothing

Skipping a grant fails closed: the issue is readable by fewer people, never more.

- **Membership of a security level without access to the project.** Jira requires both.
- **Team-managed projects.** They keep their permissions in another place, which this version does
  not read, so nobody can read their issues through it. Neither can anyone read those of archived or
  deleted projects.
- **Public access**, for people who are not signed in, unless you pass `anonymous=True`. A site can
  also switch public access off as a whole, and the project's own settings do not say so.
- **Customers of a service project** who use its portal only. They do not open the issue in Jira.
- **What administrators could do.** An administrator can add themselves to a level, but does not see
  the issue until then.
- **Kinds of holder that this version does not know.**

`access` returns `(Access(),)` for an issue nobody can read, so list those after the first sync:

```python
unreadable = [issue_id for issue_id, levels in jira.access_many(issue_ids).items() if levels == (Access(),)]
```

Attachments and the issue's own fields are read by whoever reads the issue.

## Credentials

The indexing user needs the global permission *Administer Jira*. Without it Jira does not show who is
in a security level, and `access` raises an error rather than guess. It must also see every issue you
index: be allowed to browse each project, and be a member of each security level. Jira answers in
the same way for an issue that is gone and for one the user may not see, and the issue is then
readable by nobody: writing that to the chunks revokes every grant.

With OAuth, `base_url` is `https://api.atlassian.com/ex/jira/<cloud id>`, and the scopes are
`read:jira-work` and `manage:jira-configuration`, with `read:jira-user` to read a user's groups.

Any other error, such as a rate limit (429), a server error (5xx) or lost credentials (401), is
raised. So is an issue that Jira reports as failed in an answer about many. An issue whose access
could not be read keeps the permissions it had until a later sync succeeds.

## Keeping permissions current

`access_many` reads 100 issues in one request, and each project, role and security level once, so a
large project takes little more than one request for every 100 issues:

```python
from itertools import batched  # Python 3.12

for batch in batched(issue_ids, 1000):
    for issue_id, levels in jira.access_many(batch).items():
        backend.set_metadata({cid: acl.with_access(md, levels) for cid, md in chunks(issue_id).items()})
```

Everything in one call is read after the call starts, so a change made before it is always seen.
Keep the batches small enough to repeat after an error.

The answer takes several requests. If a issue's security level is changed and the project's rules are too while they
run, the levels can mix old and new and let in somebody whom neither did, until the next call. Where that matters,
call twice and store the levels only if both answers are equal, as [`wardowl sync`](sync-command.md) does.

Two kinds of change matter, and Jira announces only one of them:

- **A change to the issue**: its security level, project, assignee, reporter, or a field that a rule
  names. A Forge app receives
  [`avi:jira:updated:issue`](https://developer.atlassian.com/platform/forge/events-reference/jira/)
  and `avi:jira:assigned:issue`. Without one, search for the issues changed since the last sync.
- **A change to the rules**: who holds a project role, what the permission scheme grants, who is a
  member of a security level. It changes no issue, and Atlassian's list of events has none for it.
  Sync every issue of the project on a schedule.

Until a change is synced, the chunks keep their old permissions: sync often enough that this window
is acceptable, and keep the schedule even with events, since one that is lost would otherwise never
be made up for.

Check that each write reached the chunks, and let only one writer at a time work on an issue. Both are
described for Google Drive, and nothing about them is different here:
[Checking that a sync reached the chunks](google-drive.md#checking-that-a-sync-reached-the-chunks)
and [One writer at a time for each file](google-drive.md#one-writer-at-a-time-for-each-file). Do not
use the time of the issue's last update as the revision there: a change to the rules leaves it as it
was.

## Checking the mapping

The connector was compared with a live Jira Cloud site on 2027-01-01: 3,200 answers for an
administrator and a second user, without a difference ([results](../validation.md)). The projects,
security levels, roles and issues had random rules, and between rounds the permission schemes, the
roles, the levels, the project leads and the fields of a quarter of the issues changed. Not covered
there: team-managed and archived projects, readers who are not signed in, and comments shown to a
group, which the site had switched off. Those rest on tests with a model of a site, which answers in
the shapes Atlassian documents. Jira has no call that says whether another user may read a comment, so
comments shown to a role were compared with the role they were given.

[`jira_live.py`](https://github.com/muzakkirhussain011/wardowl/blob/main/validation/jira_live.py)
repeats the comparison on a test site of yours. It creates projects, groups, roles, schemes and
issues and deletes them again, so do not point it at a site people work on.

Your own site may be set up differently, so compare a few answers there too.
`POST /rest/api/3/permissions/check` says which issues a user may browse, counting the project and
the security level. It takes up to 1,000 issue ids and needs *Administer Jira*:

```python
from wardowl import Hit

asked = [{"permissions": ["BROWSE_PROJECTS"], "issues": [int(i) for i in issue_ids], "projects": []}]
body = {"accountId": account_id, "globalPermissions": [], "projectPermissions": asked}
response = client.post("https://example.atlassian.net/rest/api/3/permissions/check", json=body)
response.raise_for_status()
readable = {str(i) for grant in response.json()["projectPermissions"] for i in grant["issues"]}

hits = [Hit(i, "", 1.0, acl.with_access({}, levels)) for i, levels in jira.access_many(issue_ids).items()]
assert acl.authorizer().check(subject, hits) == [hit.id in readable for hit in hits]
```

Try issues with and without a security level, in a project that only some groups may browse, each
with a user who may read them and one who may not.

Wait about ten minutes after you change who is in a group. On our test site Jira gave the old answer
and the new one in turn for eight minutes after a user had joined a group, and a steady answer after
that. A comparison made in between shows differences that are Jira's own.
