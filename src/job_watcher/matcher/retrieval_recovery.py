"""Automatic, bounded re-requests of retrievals that ended on a network failure.

The web reader's durable job retries span minutes, so a host or network outage
finalizes every request made during it and the vacancy keeps only its source post.
This sweep re-requests such current matcher-owned source retrievals after
increasing delays, through the reviewed replay path: every entry is rechecked under
the slot lock, re-requested with ``force=True`` and ``notify=False`` (no urgent
alert), and access/blocked or permanent failures are never selected. Each slot gets
at most ``len(DELAYS)`` recovery attempts, counted in ``retrieval_recovery``.
"""

from datetime import timedelta
import json

from psycopg.types.json import Jsonb

from .retrieval_replay import ReplayEntry, _CLASS_SQL, apply_retrieval_replay

# Final failure codes a later attempt may resolve: transport failures from page
# fetches and the Hirify API.
TRANSIENT = (
    "timeout",
    "dns_error",
    "connection_error",
    "tls_error",
    "partial_response",
    "hirify_transport_failure",
    "original_host_cooldown",
)
# Delay after the latest failure before recovery attempt 1, 2 and 3.
DELAYS = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))
# Older requests concern vacancies that are likely closed.
MAX_AGE = timedelta(days=30)
BATCH = 20
INTERVAL_SECONDS = 600
# A retrying request whose scheduled retry is this far in the past has lost its
# reader job; it is finalized as failed instead of waiting forever.
STALE_RETRY = timedelta(hours=1)


def live_request_sql(d="d", now="now()", *, recovery=True):
    """SQL predicate: description request ``d`` may still deliver content.

    Pending work, a retry that is still scheduled, or (with ``recovery``) a
    transient failure whose automatic recovery attempt is still to come. ``now``
    is an SQL expression.
    """
    transient = ",".join(f"'{code}'" for code in TRANSIENT)
    in_flight = f"""({d}.state='pending'
      OR ({d}.state='retrying' AND COALESCE(({d}.result->>'retry_after')::timestamptz,
        {d}.updated_at)>{now}-interval '{int(STALE_RETRY.total_seconds())} seconds'))"""
    if not recovery:
        return in_flight
    return f"""({in_flight}
      OR ({d}.state='failed' AND {d}.result->>'error_code' IN ({transient})
        AND COALESCE({d}.result->>'http_status','') NOT IN ('401','403','999')
        AND {d}.created_at>={now}-interval '{MAX_AGE.days} days'
        AND EXISTS(SELECT 1 FROM observation_heads lh WHERE lh.source_id={d}.source_id
          AND lh.external_id={d}.external_id AND lh.source_revision={d}.source_revision)
        AND COALESCE((SELECT lr.attempts FROM retrieval_recovery lr
          WHERE lr.source_id={d}.source_id AND lr.external_id={d}.external_id
            AND lr.source_revision={d}.source_revision AND lr.target_url={d}.target_url),0)
          <{len(DELAYS)}))"""


def finalize_stale_retries(conn, processor, now, *, limit=BATCH):
    """End ``retrying`` requests whose scheduled retry is long past as failed.

    The web reader reports the final outcome when its job gives up; this covers
    results lost before that existed. The stored interim result is accepted
    again without ``retry_after`` through the normal result path (post fallback,
    vacancy reprocessing). Most stale retries close their recovery budget.
    Host cooldowns preserve the remaining budget because a paused request may
    never have reached the website. Returns the request IDs.
    """
    from job_watcher.contracts.content import DescriptionResult, DescriptionResultV2
    from .opportunities import process_result
    from .semantic_repository import _lock

    rows = conn.execute(
        """SELECT request_id,source_id,external_id,source_revision,target_url,result
        FROM description_requests WHERE state='retrying'
          AND COALESCE((result->>'retry_after')::timestamptz,updated_at)<%s
        ORDER BY updated_at,request_id LIMIT %s""",
        (now - STALE_RETRY, limit),
    ).fetchall()
    if not rows:
        return []
    if processor.codex and processor.codex.enabled:
        _lock(conn)
    finalized = []
    for request_id, source_id, external_id, revision, url, raw in rows:
        model = DescriptionResultV2 if "retrieval_generation" in raw else DescriptionResult
        message = (raw.get("message") or "").replace(
            "A retry is scheduled;", "The scheduled retry did not complete;"
        )
        result = model.model_validate_json(
            json.dumps({**raw, "retry_after": None, "message": message[:500] or None})
        )
        if result.error_code != "original_host_cooldown":
            conn.execute(
                """INSERT INTO retrieval_recovery VALUES(%s,%s,%s,%s,%s,%s,'stale_retry')
                ON CONFLICT(source_id,external_id,source_revision,target_url) DO UPDATE
                SET attempts=GREATEST(retrieval_recovery.attempts,EXCLUDED.attempts),
                    last_attempt_at=EXCLUDED.last_attempt_at,last_outcome=EXCLUDED.last_outcome""",
                (source_id, external_id, revision, url, len(DELAYS), now),
            )
        affected = process_result(
            conn,
            result,
            processor.content,
            now,
            exclude_removed=processor.admission.exclude_unavailable,
        )
        # A result the normal path declines (for example an older discovery
        # generation) still must not stay retrying forever.
        declined = conn.execute(
            "UPDATE description_requests SET state='failed',result=%s,updated_at=%s "
            "WHERE request_id=%s AND state='retrying' RETURNING vacancy_id",
            (Jsonb(result.model_dump(mode="json")), now, request_id),
        ).fetchone()
        if declined:
            affected = set(affected) | {declined[0]}
        for ident in sorted(affected, key=str):
            processor.process_current(conn, ident, now, notify=False, refresh_policy=False)
        finalized.append(request_id)
    return finalized


def due_recoveries(conn, now, limit=BATCH):
    """Current failed source retrievals whose next recovery attempt is due."""
    rows = conn.execute(
        "SELECT * FROM (SELECT d.request_id,d.source_id,d.external_id,d.source_revision,"
        "d.source_hash,d.target_url,d.payload->>'extraction_version',d.retrieval_generation,"
        + _CLASS_SQL
        + """ AS failure_class,d.updated_at,COALESCE(r.attempts,0) AS attempts
        FROM description_requests d
        JOIN observation_heads h USING(source_id,external_id,source_revision)
        LEFT JOIN retrieval_recovery r USING(source_id,external_id,source_revision,target_url)
        WHERE d.state='failed' AND d.created_at>=%(oldest)s
          AND COALESCE(d.result->>'http_status','') NOT IN ('401','403','999')
          AND COALESCE(r.attempts,0)<%(max_attempts)s) c
        WHERE failure_class=ANY(%(classes)s)
          AND updated_at<=%(now)s-(%(delays)s::interval[])[attempts+1]
        ORDER BY updated_at,request_id LIMIT %(limit)s""",
        dict(
            oldest=now - MAX_AGE,
            max_attempts=len(DELAYS),
            classes=list(TRANSIENT),
            now=now,
            delays=list(DELAYS),
            limit=limit,
        ),
    ).fetchall()
    entries = []
    for row in rows:
        try:
            entries.append(
                ReplayEntry(
                    request_id=row[0],
                    source_id=row[1],
                    external_id=row[2],
                    source_revision=row[3],
                    source_hash=row[4],
                    target_url=row[5],
                    old_extraction_version=row[6],
                    retrieval_generation=row[7],
                    failure_class=row[8],
                )
            )
        except ValueError:
            # Not a canonical public slot: replay would refuse it every time.
            continue
    return entries


def recover_retrievals(conn, now, *, current_extraction_version, limit=BATCH, dry_run=False):
    """Re-request due transient failures; returns applied and skipped entries."""
    entries = due_recoveries(conn, now, limit)
    if dry_run or not entries:
        return dict(due=[e.wire() for e in entries], applied=[], skipped=[])
    result = apply_retrieval_replay(
        conn,
        dict(
            kind="matcher_source_retrieval_replay",
            version=1,
            desired_extraction_version=current_extraction_version,
            failure_classes=sorted({e.failure_class for e in entries}),
            entries=[e.wire() for e in entries],
        ),
        now,
        current_extraction_version=current_extraction_version,
        limit=max(limit, len(entries)),
    )
    # A skipped slot also uses an attempt, so a persistent refusal cannot be
    # reselected on every sweep.
    outcomes = [(item["entry"], "requested") for item in result["applied"]] + [
        (item["entry"], item["reason"]) for item in result["skipped"]
    ]
    for entry, outcome in outcomes:
        conn.execute(
            """INSERT INTO retrieval_recovery VALUES(%s,%s,%s,%s,1,%s,%s)
            ON CONFLICT(source_id,external_id,source_revision,target_url) DO UPDATE
            SET attempts=retrieval_recovery.attempts+1,last_attempt_at=EXCLUDED.last_attempt_at,
                last_outcome=EXCLUDED.last_outcome""",
            (
                entry["source_id"],
                entry["external_id"],
                entry["source_revision"],
                entry["target_url"],
                now,
                outcome,
            ),
        )
    return dict(
        due=[e.wire() for e in entries], applied=result["applied"], skipped=result["skipped"]
    )
