"""Matcher-owned admission and aggregate fences, independent of reader cursors."""

from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.events import EventEnvelope
from job_watcher.contracts.filtering import ProcessingDecision
from job_watcher.contracts.live import PublicationV2
from job_watcher.domain.admission import admit_publication, admission_fingerprint
from job_watcher.infrastructure.outbox import enqueue_event

# Definitive removals at the source. Access, sign-in and transport failures are not.
REMOVED_CODES = frozenset({"not_found", "job_not_found", "job_archived", "hirify_not_found"})
GATE_REASONS = frozenset({"vacancy_unavailable", "vacancy_stale"})


def refresh_admission(conn, publications, settings, profiles, now):
    fingerprint = admission_fingerprint(settings, profiles)
    for pub in publications:
        if not isinstance(pub, PublicationV2):
            continue
        key = (pub.source_id, pub.external_id, pub.source_revision)
        result = admit_publication(pub, settings)
        if conn.execute(
            "SELECT 1 FROM admission_overrides WHERE source_id=%s AND external_id=%s "
            "AND source_revision=%s AND content_hash=%s",
            (*key, pub.content_hash),
        ).fetchone():
            result = result.model_copy(update={"state": "admitted", "reason": "manual_override"})
        conn.execute(
            """INSERT INTO publication_admission VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(source_id,external_id,source_revision) DO UPDATE SET
            policy_fingerprint=EXCLUDED.policy_fingerprint,state=EXCLUDED.state,
            reason=EXCLUDED.reason,template_hits=EXCLUDED.template_hits,
            decided_at=EXCLUDED.decided_at WHERE
            (publication_admission.policy_fingerprint,publication_admission.state,publication_admission.reason)
            IS DISTINCT FROM (EXCLUDED.policy_fingerprint,EXCLUDED.state,EXCLUDED.reason)""",
            (
                *key,
                pub.content_hash,
                fingerprint,
                result.state,
                result.reason,
                Jsonb(result.template_hits),
                now,
            ),
        )


def admitted_publications(conn, publications):
    return [
        p
        for p in publications
        if not conn.execute(
            "SELECT 1 FROM publication_admission WHERE source_id=%s AND external_id=%s "
            "AND source_revision=%s AND state='locally_filtered'",
            (p.source_id, p.external_id, p.source_revision),
        ).fetchone()
    ]


def set_processing_state(conn, vacancy_id, state, reason, now):
    row = conn.execute(
        """INSERT INTO vacancy_processing(vacancy_id,through_version,state,reason,decided_at,invalidated_through)
        SELECT %s,current_version,%s,%s,%s,CASE WHEN %s='ready' THEN -1 ELSE current_version END
        FROM vacancies WHERE vacancy_id=%s
        ON CONFLICT(vacancy_id) DO UPDATE SET sequence=EXCLUDED.sequence,
        through_version=EXCLUDED.through_version,state=EXCLUDED.state,
        invalidated_through=GREATEST(vacancy_processing.invalidated_through,EXCLUDED.invalidated_through),
        reason=EXCLUDED.reason,decided_at=EXCLUDED.decided_at
        WHERE (vacancy_processing.state,vacancy_processing.reason,vacancy_processing.through_version)
        IS DISTINCT FROM (EXCLUDED.state,EXCLUDED.reason,EXCLUDED.through_version)
        RETURNING sequence,through_version,invalidated_through""",
        (vacancy_id, state, reason, now, state, vacancy_id),
    ).fetchone()
    if row:
        enqueue_event(
            conn,
            "vacancy.processing.changed",
            EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=now,
                correlation_id=uuid4(),
                payload=ProcessingDecision(
                    vacancy_id=vacancy_id,
                    sequence=row[0],
                    through_version=row[1],
                    invalidated_through=row[2],
                    state=state,
                    reason=reason,
                    decided_at=now,
                ),
            ),
        )


def newest_post_at(publications):
    """Newest source post time; a repost makes the vacancy current again."""
    return max((p.published_at or p.discovered_at for p in publications), default=None)


def removed_at_source(conn, publications):
    """Every job link's latest retrieval confirmed removal; unknown links never count."""
    from .opportunities import content_key_for

    keys = sorted(
        {
            key
            for p in publications
            if isinstance(p, PublicationV2)
            and not (key := content_key_for(conn, p)).startswith("telegram:")
        }
    )
    if not keys:
        return False
    rows = conn.execute(
        """SELECT DISTINCT ON (target_url) target_url,state,result->>'error_code'
        FROM description_requests WHERE target_url=ANY(%s) AND state<>'superseded'
        ORDER BY target_url,updated_at DESC""",
        (keys,),
    ).fetchall()
    return len(rows) == len(keys) and all(
        state == "failed" and code in REMOVED_CODES for _, state, code in rows
    )


def overridden(conn, publications):
    return any(
        conn.execute(
            "SELECT 1 FROM admission_overrides WHERE source_id=%s AND external_id=%s "
            "AND source_revision=%s AND content_hash=%s",
            (p.source_id, p.external_id, p.source_revision, p.content_hash),
        ).fetchone()
        for p in publications
        if isinstance(p, PublicationV2)
    )


def vacancy_gate(conn, publications, settings, now):
    """Reason to keep an admitted vacancy out of automatic work, or None."""
    limit = getattr(settings, "max_vacancy_age_days", None)
    newest = newest_post_at(publications)
    stale = limit is not None and newest is not None and newest < now - timedelta(days=limit)
    unavailable = getattr(settings, "exclude_unavailable", False) and removed_at_source(
        conn, publications
    )
    if not (stale or unavailable) or overridden(conn, publications):
        return None
    return "vacancy_unavailable" if unavailable else "vacancy_stale"


def prepare_publications(conn, vacancy_id, publications, settings=None, profiles=(), now=None):
    now = now or datetime.now(UTC)
    if settings is not None:
        refresh_admission(conn, publications, settings, profiles, now)
    admitted = admitted_publications(conn, publications)
    old = conn.execute(
        "SELECT state,reason FROM vacancy_processing WHERE vacancy_id=%s", (vacancy_id,)
    ).fetchone()
    gate = None
    if admitted and settings is not None:
        gate = vacancy_gate(conn, admitted, settings, now)
    elif admitted and old and old[0] == "locally_filtered" and old[1] in GATE_REASONS:
        # Callers without settings keep the latest gate decision.
        gate = old[1]
    if not admitted or gate:
        conn.execute("DELETE FROM current_content_jobs WHERE vacancy_id=%s", (vacancy_id,))
        conn.execute(
            "UPDATE codex_jobs SET state='superseded',lease_token=NULL WHERE vacancy_id=%s "
            "AND state IN ('pending','processing','failed','waiting_content',"
            "'content_unavailable','screened_out')",
            (vacancy_id,),
        )
        set_processing_state(
            conn, vacancy_id, "locally_filtered", gate or "all_publications_filtered", now
        )
        return []
    if old and old[0] == "locally_filtered":
        set_processing_state(conn, vacancy_id, "ready", "publication_admitted", now)
    return admitted


def reprocess_publication(conn, config, source_id, external_id, revision, now):
    from .repository import current_observations
    from .semantic_repository import _lock, enqueue_vacancy

    _lock(conn)
    row = conn.execute(
        """SELECT o.vacancy_id,o.payload FROM observation_heads h JOIN observations o
        USING(source_id,external_id,source_revision) WHERE h.source_id=%s AND h.external_id=%s
        AND h.source_revision=%s""",
        (source_id, external_id, revision),
    ).fetchone()
    if not row:
        raise ValueError("reprocess requires the current exact publication revision")
    pub = PublicationV2.model_validate_json(json.dumps(row[1]))
    conn.execute(
        "INSERT INTO admission_overrides VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (source_id, external_id, revision, pub.content_hash, now),
    )
    pubs = prepare_publications(
        conn, row[0], current_observations(conn, row[0]), config.admission, config.profiles, now
    )
    if config.codex.enabled:
        content = getattr(config, "content", None)
        if content and content.enabled:
            from .opportunities import ensure_content

            ensure_content(conn, row[0], pubs, content, now, force=True)
        enqueue_vacancy(conn, row[0], config.profiles, config.codex, now, content=content)
        changed = conn.execute(
            "UPDATE codex_jobs j SET state='pending',force_evaluation=true,attempts=0,next_attempt_at=%s "
            "FROM publication_content_bindings b WHERE b.job_id=j.job_id "
            "AND b.source_id=%s AND b.external_id=%s AND b.source_revision=%s "
            # Re-enqueueing turns a Jev drop back to pending; the owner's request
            # still overrides that drop.
            "AND (j.state='screened_out' OR (j.state='pending' AND EXISTS(SELECT 1 "
            "FROM jev_shadow s WHERE s.job_id=j.job_id AND s.state='succeeded' AND NOT s.send))) "
            "RETURNING j.job_id",
            (now, source_id, external_id, revision),
        ).fetchone()
        if changed:
            set_processing_state(conn, row[0], "ready", "manual_full_evaluation", now)
    return {
        "admitted": bool(pubs),
        "source_id": source_id,
        "external_id": external_id,
        "source_revision": revision,
    }


def backfill_admission(conn, config, now, *, limit=100, after=None):
    from .repository import current_observations
    from .semantic_repository import _lock

    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("invalid admission page limit")
    _lock(conn)
    rows = conn.execute(
        "SELECT vacancy_id FROM vacancies WHERE (%s::uuid IS NULL OR vacancy_id>%s) "
        "ORDER BY vacancy_id LIMIT %s",
        (after, after, limit),
    ).fetchall()
    for (ident,) in rows:
        prepare_publications(
            conn, ident, current_observations(conn, ident), config.admission, config.profiles, now
        )
    return {
        "examined": len(rows),
        "next_after": str(rows[-1][0]) if rows else after,
        "complete": len(rows) < limit,
    }
