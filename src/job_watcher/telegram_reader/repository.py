"""telegram_reader-owned publication history and transactional event emission."""

import json
from datetime import UTC, datetime
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.events import EventEnvelope
from job_watcher.contracts.publications import PublicationPayload, content_hash
from job_watcher.domain.publication_revision import SubmissionResult, decide_revision
from job_watcher.infrastructure.outbox import enqueue_event


def persist_publication(conn, publication, correlation_id=None):
    key = (publication.source_id, publication.external_id)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (json.dumps(key),))
    head = conn.execute(
        "SELECT source_revision FROM publication_heads WHERE source_id=%s AND external_id=%s",
        key,
    ).fetchone()
    existing = conn.execute(
        "SELECT content_hash FROM publications WHERE source_id=%s AND external_id=%s AND source_revision=%s",
        (*key, publication.source_revision),
    ).fetchone()
    digest = content_hash(publication)
    decision = decide_revision(
        existing[0] if existing else None,
        digest,
        publication.source_revision,
        head[0] if head else None,
    )
    if not decision.created:
        return SubmissionResult("/".join(key), head[0], False, None)
    payload = PublicationPayload(
        **publication.model_dump(exclude={"content_hash"}),
        source_type="telegram",
        content_hash=digest,
    )
    sequence = conn.execute(
        """INSERT INTO publications (source_id,external_id,source_revision,content_hash,payload)
        VALUES (%s,%s,%s,%s,%s) RETURNING ingest_sequence""",
        (*key, publication.source_revision, digest, Jsonb(payload.model_dump(mode="json"))),
    ).fetchone()[0]
    if decision.advance_head:
        conn.execute(
            """INSERT INTO publication_heads VALUES (%s,%s,%s)
            ON CONFLICT (source_id,external_id) DO UPDATE SET source_revision=EXCLUDED.source_revision""",
            (*key, publication.source_revision),
        )
    conn.execute(
        """INSERT INTO source_cursors VALUES (%s,%s) ON CONFLICT (source_id)
        DO UPDATE SET ingest_sequence=GREATEST(source_cursors.ingest_sequence,EXCLUDED.ingest_sequence)""",
        (publication.source_id, sequence),
    )
    event_id = uuid4()
    enqueue_event(
        conn,
        "publication.observed",
        EventEnvelope(
            event_id=event_id,
            schema_version=1,
            occurred_at=datetime.now(UTC),
            correlation_id=correlation_id or uuid4(),
            payload=payload,
        ),
    )
    return SubmissionResult(
        "/".join(key),
        publication.source_revision if decision.advance_head else head[0],
        True,
        event_id,
    )
