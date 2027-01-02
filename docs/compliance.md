# Compliance mapping

Which controls of common frameworks wardowl helps you meet, and what stays with you. wardowl is
a library, not a service: it is not certified or attested against any framework, and using it does
not make a system compliant. An auditor assesses your whole system; this page shows where
wardowl is the mechanism and where the evidence comes from.

## What wardowl provides

- **Access control at retrieval.** Every chunk reaching a reranker, a model or a tool is permitted
  for the subject, decided by your authorizer and checked again after a pre-filtered search
  ([Security model](security.md), S1 and S6).
- **Failing closed.** A permission service that fails, times out or answers badly returns nothing
  (S2).
- **Tenant separation.** A subject of one tenant never receives another tenant's chunk, even with
  shared ids and one cache (S3).
- **Bounded revocation.** Cached decisions last at most `ttl`, and `invalidate()` drops them at once
  ([Revocation and consistency](revocation.md)).
- **An audit trail without content.** A `RetrievalEvent` per call, with ids, counts and outcome,
  never query or chunk text (S10), written by `JsonLinesAudit` or exported with OpenTelemetry
  ([Operations](operations.md)). Delivery to `observers` is best-effort: a sink that cannot write
  is logged and counted (`wardowl.observer_failures`), and retrieval goes on. Where an audit control
  must not have gaps, give its observer in `required_observers`: a retrieval it cannot record then
  returns nothing ([When an observer fails](operations.md#when-an-observer-fails)).

## Framework mapping

| Framework | Control | How wardowl helps | Your part |
|---|---|---|---|
| ISO/IEC 27001:2022 | 5.15 Access control, 8.3 Information access restriction | Enforces your access rules on every retrieval, in every supported store | The access policy, and keeping permissions on chunks current |
| ISO/IEC 27001:2022 | 5.18 Access rights | `invalidate()` and `ttl` bound how long a removed right keeps working | Calling `invalidate()` when rights change, and the review process |
| ISO/IEC 27001:2022 | 8.15 Logging, 8.16 Monitoring activities | Retrieval events and metrics, with alerts in the [operations guide](operations.md) | Storing, protecting and reviewing the logs |
| SOC 2 (Trust Services Criteria) | CC6.1, CC6.3 Logical access | Authorization decided per subject and chunk, failing closed | Authentication, provisioning and access reviews |
| SOC 2 (Trust Services Criteria) | CC7.2 Monitoring | Events, `violations` and `CacheStats` to alert on | Monitoring and incident response ([runbook](runbook.md)) |
| GDPR | Art. 25 Data protection by design, Art. 32 Security of processing | Personal data in documents reaches only those permitted, and audit events hold no content | Lawful basis, records of processing, data subject requests |
| HIPAA Security Rule | 45 CFR 164.312(a)(1) Access control, 164.308(a)(4) Information access management | Limits retrieval of ePHI to permitted users | Risk analysis, workforce policies, encryption and transport security |
| HIPAA Security Rule | 45 CFR 164.312(b) Audit controls | Records each retrieval: who, which chunks, outcome; with `required_observers`, returns nothing it could not record | Retaining and examining the records |
| OWASP Top 10 for LLM Applications | LLM09:2026 Vector and Embedding Weaknesses (LLM08 in 2025) | Permission-aware retrieval and tenant partitioning, enforced outside the model, which is the mitigation OWASP recommends | Securing the vector store itself |

The HIPAA rows refer to the Security Rule in force. Proposed amendments have not been finalized.

## Retention and deletion

wardowl stores no documents and keeps no history of its own:

- **Chunks** live in your vector store. Deleting a document there removes it from retrieval at once.
- **Cached decisions and filters** hold permission answers for a subject, never document content,
  and none is used after `ttl` (30 seconds by default). In the process, an answer past its time
  stays in memory, under a key that holds the whole `Subject` (id, groups and attributes), until it
  is looked up again, until the cache holds more than `maxsize` answers (100,000 by default) and
  drops the oldest, or until `invalidate()` removes it; `stats().entries` counts such answers too.
  In a shared Redis cache, answers expire within `ttl`, and each subject's index of them within
  `ttl` plus a minute of its last write. Each `invalidate()` writes an epoch that stays in Redis for
  `ttl` plus `source_staleness` plus an hour. The Redis key names of all three hold a digest of the
  subject id (BLAKE2b, 128 bits, without a key), not the id itself
  ([Operations](operations.md#sharing-the-cache-across-processes)).
- **Permissions on other people's documents** name the people they are shared with. A sync
  connector writes them into the chunks' metadata: the Google Drive connector puts each grantee's
  address, lowercased, in `allowed_users` on every chunk of every document shared with them, and the
  Confluence and Jira connectors the Atlassian account ids of the people a space, page, project or
  issue names. They stay
  there until the document is synced again or its chunks' metadata is replaced with
  `set_metadata`.
- **Email addresses of readers**, when searches use [`AtlassianPeople`](integrations/confluence.md#how-confluence-access-maps-onto-subjects).
  Each is sent to Atlassian, over TLS and in the request's body, and kept in the process with the
  account id and groups found, until 10,000 later readers push it out. Errors never name it.
- **Audit events** contain the subject id, chunk ids, counts and outcome, and the query only as an
  HMAC when you supply a key. Where they are kept and for how long is set by your observer and your
  log storage, so your retention policy applies to them.

To erase a person's data, delete their documents from the store and their entries from your audit
log under your retention rules, and take their identifier out of the permissions of documents
shared with them, by syncing those documents again or with `set_metadata`. `invalidate(subject_id)`
then drops their cached answers in the process at once; what it leaves in Redis expires on its own,
within the times above. Where erasure matters, give subjects opaque ids rather than email
addresses: the id is what events and permissions carry.

## What wardowl does not cover

Authentication, encryption at rest and in transit, the security of the stores and permission
services, the content of model output, and the organizational controls every framework requires.
See [Threat model](threat-model.md#out-of-scope).
