# 0006. Permission sync copies each source's sharing onto the chunks, failing closed

Status: accepted, 2026-10-17; Confluence decided 2027-01-01

## Context

Most documents a company indexes live in a system that already decides who may read them: Google
Drive, SharePoint, Confluence. Retrieval has to follow those decisions, and keep following them as
sharing changes. Three ways were considered:

- **Ask the source at query time**, hit by hit. Drive and Graph have no "may this user read these
  files" call for a batch of documents, so this is one request per hit, and it can only post-filter:
  a selective user gets almost nothing back (see the benchmarks).
- **Mirror the source's sharing into a relationship store** (OpenFGA, SpiceDB). It works with the
  existing authorizers, but it still needs the same sync, plus a service to run, and the store
  then answers with lists of documents rather than a filter inside the search.
- **Copy each document's sharing onto its chunks**, in the fields `MetadataACLAuthorizer` reads.
  Every store pre-filters on them, nothing is called at query time, and `set_metadata` already
  updates them without re-embedding.

## Decision

`wardowl.sync` copies sharing onto the chunks.

- A connector reads one document's sharing and returns `Access(users, groups, everyone)`, a
  source-neutral answer. `with_access` writes it into a chunk's metadata, replacing both
  permission fields and keeping every other key, and the backend's `set_metadata` stores it.
- Group membership is not copied. A grant to a group stays a group name, and the application gives
  each subject every group it belongs to, directly or not, when the user signs in. A user joining
  or leaving a group then needs no sync.
- Connectors fail closed. A grant counts only when it opens the document's content and can be read
  with certainty; everything else (sharing by link alone, deleted accounts, expired or unreadable
  grants, view-only grants, grants a container's settings shut out, unknown kinds) grants nothing.
  An error from the source raises, so a failed read never changes a document's permissions.
- Connectors take the source's client from the application and never import it, so they add no
  dependency. Their tests run on the response shapes the source documents.

Google Drive is the first connector (`wardowl.sync.google_drive`), Confluence Cloud the second
(`wardowl.sync.confluence`) and Jira Cloud the third (`wardowl.sync.jira`).

### Sources that ask more than one question

Drive's rules are a union of grants, which fits one pair of fields. Confluence's are an intersection:
the space's access, and every view restriction on the page and above it. Membership is resolved when
the user signs in, so "Ann, or HR" and "Engineering" cannot be merged at sync time without losing or
adding readers. Three ways were considered:

- **Copy the membership too**, and store each page's readers as users. One field would do, but every
  change of a group would then be a sync of all its pages, which this decision set out to avoid.
- **Store the levels in one field**, as a rule to evaluate. No store can filter on it.
- **Give each level a pair of fields**, and require them all with `AllOf`. Every store can filter on
  that already.

`AccessLevels(count)` does the third. The number of levels is fixed, since a filter cannot ask for
"every level there is", and it brings three rules that keep a mistake from opening a page:

- The number is part of the field names (`allowed_groups_2of3`). Reading with a smaller number than
  the chunks were written with then finds no fields and refuses, instead of leaving a level unread.
- The plain fields are written empty, so a plain `MetadataACLAuthorizer` refuses these chunks.
- A page with more levels than there are fields has the closest ones merged into the names they
  share. Whoever matches the merged level matches each of them, so this only ever removes readers.

Jira's rules are an intersection too, of at most three: the project's permission to browse, the
issue's security level, and the group or role a comment is shown to. Three levels hold them exactly.

## Consequences

- A sharing change applies after the next sync of that document, not at once. Sources with a
  changes feed (Drive's `changes.list`) keep this to the sync interval.
- Subjects must use the source's identifiers: email addresses for Drive. Mixing identity schemes
  never over-grants: under `MetadataACLAuthorizer` it denies, and a permission service that
  refuses such ids raises `UnsupportedSubject`, which fails closed too. SpiceDB refuses an email
  address as a subject id, and OpenFGA refuses Drive's default `domain:` groups when groups are
  sent as contextual tuples ([Google Drive](../integrations/google-drive.md#with-openfga-or-spicedb-as-well)).
- A filter for a source with levels has two conditions per level, for every search. Changing the
  number of levels means syncing every page again, and until then they are readable by nobody.
- SharePoint returns site-group grants as numeric ids that Graph does not resolve; its connector
  needs SharePoint's own REST API, and live testing before it ships.
