"""Reader-owned atomic message revisions, raw events, and history progress."""

from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.events import EventEnvelopeV2
from job_watcher.contracts.live import PublicationV2
from job_watcher.domain.publication_revision import SubmissionResult
from job_watcher.infrastructure.inbox import quarantine
from job_watcher.infrastructure.outbox import enqueue_event


class NeedsRefetch(ValueError):
    pass


def revision_action(old_hash, old_edit, new_hash, new_edit, authoritative=False):
    if old_hash == new_hash:
        return "duplicate"
    if old_edit is not None and (new_edit is None or new_edit < old_edit):
        return "stale"
    if old_edit == new_edit and not authoritative:
        return "refetch"
    return "changed"


def initialize_source(conn, source, baseline_id, now):
    if not source.enabled or not source.collection_reviewed or source.peer_id is None:
        raise ValueError("source is not ready for collection")
    conn.execute(
        """INSERT INTO telegram_source_state
        (source_id,peer_id,baseline_id,history_cursor,last_success_at) VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (source_id) DO UPDATE SET
        baseline_id=CASE WHEN telegram_source_state.initialized THEN telegram_source_state.baseline_id ELSE EXCLUDED.baseline_id END,
        history_cursor=CASE WHEN telegram_source_state.initialized THEN telegram_source_state.history_cursor ELSE EXCLUDED.history_cursor END,
        initialized=true""",
        (source.id, source.peer_id, baseline_id, baseline_id, now),
    )
    peer = conn.execute(
        "SELECT peer_id FROM telegram_source_state WHERE source_id=%s", (source.id,)
    ).fetchone()[0]
    if peer != source.peer_id:
        raise ValueError("persisted source identity changed")


def ingest_message(conn, source_id, message, discovered_at, *, authoritative=False):
    state = conn.execute(
        "SELECT peer_id,baseline_id FROM telegram_source_state WHERE source_id=%s FOR UPDATE",
        (source_id,),
    ).fetchone()
    if state is None or state[0] != message.peer_id:
        raise ValueError("message is outside the persisted allowlist")
    key = (source_id, str(message.id))
    if message.id <= state[1]:
        return SubmissionResult("/".join(key), 0, False, None)
    publication = PublicationV2(
        source_id=source_id,
        external_id=str(message.id),
        source_revision=1,
        text=message.text,
        publication_url=message.publication_url,
        published_at=message.published_at,
        source_edited_at=message.edited_at,
        discovered_at=discovered_at,
        candidate_urls=message.links,
    )
    previous = conn.execute(
        """SELECT content_hash,source_revision,source_edited_at
        FROM telegram_message_state WHERE source_id=%s AND external_id=%s""",
        key,
    ).fetchone()
    if previous:
        action = revision_action(
            previous[0], previous[2], publication.content_hash, message.edited_at, authoritative
        )
        if action == "refetch":
            raise NeedsRefetch("authoritative message required for edit timestamp conflict")
        if action != "changed":
            conn.execute(
                """UPDATE telegram_message_state SET last_checked_at=%s,unavailable=false,
                source_edited_at=GREATEST(source_edited_at,%s)
                WHERE source_id=%s AND external_id=%s""",
                (discovered_at, message.edited_at, *key),
            )
            return SubmissionResult("/".join(key), previous[1], False, None)
    revision = previous[1] + 1 if previous else 1
    publication = publication.model_copy(update={"source_revision": revision})
    sequence = conn.execute(
        """INSERT INTO publications
        (source_id,external_id,source_revision,content_hash,payload) VALUES (%s,%s,%s,%s,%s)
        RETURNING ingest_sequence""",
        (*key, revision, publication.content_hash, Jsonb(publication.model_dump(mode="json"))),
    ).fetchone()[0]
    conn.execute(
        """INSERT INTO publication_heads VALUES (%s,%s,%s)
        ON CONFLICT (source_id,external_id) DO UPDATE SET source_revision=EXCLUDED.source_revision""",
        (*key, revision),
    )
    conn.execute(
        """INSERT INTO source_cursors VALUES (%s,%s) ON CONFLICT (source_id)
        DO UPDATE SET ingest_sequence=GREATEST(source_cursors.ingest_sequence,EXCLUDED.ingest_sequence)""",
        (source_id, sequence),
    )
    conn.execute(
        """INSERT INTO telegram_message_state
        (source_id,external_id,content_hash,source_revision,source_edited_at,published_at,last_checked_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (source_id,external_id) DO UPDATE SET
        content_hash=EXCLUDED.content_hash,source_revision=EXCLUDED.source_revision,
        source_edited_at=EXCLUDED.source_edited_at,last_checked_at=EXCLUDED.last_checked_at,unavailable=false""",
        (
            *key,
            publication.content_hash,
            revision,
            message.edited_at,
            message.published_at,
            discovered_at,
        ),
    )
    event_id = uuid4()
    event = EventEnvelopeV2(
        event_id=event_id,
        schema_version=2,
        occurred_at=discovered_at,
        correlation_id=uuid4(),
        payload=publication,
    )
    enqueue_event(conn, "publication.observed", event)
    from .enrichment import request_enrichment

    request_enrichment(conn, event)
    return SubmissionResult("/".join(key), revision, True, event_id)


def persist_history_page(conn, source_id, messages, through_id, now, *, authoritative=False):
    peer = conn.execute(
        "SELECT peer_id FROM telegram_source_state WHERE source_id=%s FOR UPDATE", (source_id,)
    ).fetchone()
    if peer is None or any(
        message.peer_id != peer[0] or message.id > through_id for message in messages
    ):
        raise ValueError("history page is outside the configured source or snapshot")
    created = 0
    for message in sorted(messages, key=lambda item: item.id):
        try:
            with conn.transaction():
                created += ingest_message(
                    conn, source_id, message, now, authoritative=authoritative
                ).created
        except NeedsRefetch:
            raise
        except ValueError:
            quarantine(
                conn, "telegram.raw", message.model_dump_json().encode(), "invalid_publication"
            )
    conn.execute(
        """UPDATE telegram_source_state SET history_cursor=GREATEST(history_cursor,%s),
        last_success_at=%s,consecutive_failures=0,last_error_code=NULL,next_retry_at=NULL
        WHERE source_id=%s""",
        (through_id, now, source_id),
    )
    return created


def persist_message_or_quarantine(conn, source_id, message, now, *, authoritative=False):
    try:
        with conn.transaction():
            return ingest_message(
                conn, source_id, message, now, authoritative=authoritative
            ).created
    except NeedsRefetch:
        raise
    except ValueError:
        quarantine(conn, "telegram.raw", message.model_dump_json().encode(), "invalid_publication")
        return False
