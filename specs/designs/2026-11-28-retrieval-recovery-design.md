# Automatic transient retrieval recovery

Status: approved by the owner on 2026-11-28 ("Do both": deploy plus automatic
recovery). Amends the 2026-11-20 retrieval reliability design, which kept
replay manual and dry-run-first.

## Problem

Web-reader durable job retries use delays of 1, 5, 30 and 120 seconds. A host or
network outage longer than about 2.5 minutes therefore finalizes every
description request made during it; the matcher installs the source post as
`post_fallback` content and nothing fetches the page again. Live evidence: outages
on 2026-11-19, 2026-11-20 and 2026-11-21 06:00 to 2026-11-22 19:00 UTC left 53
current vacancies on post fallback, and partial-content vacancies reached the
digest with provisional scores.

## Decision

The matcher runs a sweep every 10 minutes. It selects current matcher-owned
source retrieval slots (`description_requests` joined to `observation_heads`)
whose final failure class is one of `timeout`, `dns_error`, `connection_error`,
`tls_error`, `partial_response` or `hirify_transport_failure`, whose request is
younger than 30 days, and whose next delay has elapsed: 1 h, 6 h and 24 h after
the latest failure for recovery attempts 1 to 3. At most 20 slots per sweep.

Selected entries go through `apply_retrieval_replay`, so each one is rechecked
under the slot lock and re-requested with `force=true`, `notify=false` through
the normal outbox. Access/blocked and permanent failures are never selected, and
in-flight (`pending`/`retrying`) slots are left alone. Each applied or skipped
entry uses one attempt in the additive matcher table `retrieval_recovery`.
Successful content re-evaluates the vacancy silently; it reaches the owner
through the next digest, never as an urgent alert.

`matcher recover-retrieval [--dry-run] [--limit N]` runs or previews one sweep.

## Not changed

Web-reader retry delays, the manual replay workflow, custom/owner retrieval,
cursors, digests and alert policy. No new event contracts.

## Validation

Integration tests cover each delay boundary, the three-attempt bound, silent
requests, and exclusion of access/permanent/old/in-flight failures. Routine
implementation was done in this session (Claude Opus 5.5).
