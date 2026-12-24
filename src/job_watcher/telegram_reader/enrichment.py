"""Reader-owned enrichment requests and fenced publication revisions."""

from datetime import UTC, datetime
import json
from uuid import NAMESPACE_URL, uuid4, uuid5

from psycopg.types.json import Jsonb

from job_watcher.contracts.events import EventEnvelopeV2
from job_watcher.contracts.live import PublicationV2
from job_watcher.infrastructure.outbox import enqueue_event
from job_watcher.web_reader.hirify_normalization import hirify_job_id


def request_enrichment(conn, event):
    publication = event.payload
    ids = {hirify_job_id(url) for url in publication.candidate_urls} - {None}
    if len(ids) != 1:
        return False
    ident = uuid5(
        NAMESPACE_URL,
        "hirify-enrichment:"
        + publication.source_id
        + ":"
        + publication.external_id
        + ":"
        + str(publication.source_revision),
    )
    existing = conn.execute("SELECT 1 FROM outbox WHERE event_id=%s", (ident,)).fetchone()
    if existing:
        return False
    enqueue_event(
        conn, "publication.enrichment.requested", event.model_copy(update={"event_id": ident})
    )
    return True


def request_retained(conn, config, *, limit=100, after=0):
    if type(limit) is not int or not 1 <= limit <= 10000 or type(after) is not int or after < 0:
        raise ValueError("invalid retained enrichment page")
    sources = [s.id for s in config.sources if s.enabled and s.collection_reviewed]
    rows = conn.execute(
        """SELECT first_seen.ingest_sequence,raw.payload FROM telegram_message_state m
        JOIN LATERAL (SELECT min(p.ingest_sequence) AS ingest_sequence FROM publications p
            WHERE p.source_id=m.source_id AND p.external_id=m.external_id) first_seen ON true
        JOIN LATERAL (SELECT p.payload FROM publications p
            WHERE p.source_id=m.source_id AND p.external_id=m.external_id AND p.content_hash=m.content_hash
            ORDER BY p.source_revision DESC LIMIT 1) raw ON true
        WHERE m.source_id=ANY(%s) AND first_seen.ingest_sequence>%s
        ORDER BY first_seen.ingest_sequence LIMIT %s""",
        (sources, after, limit),
    ).fetchall()
    count = 0
    for sequence, data in rows:
        publication = PublicationV2.model_validate_json(json.dumps(data))
        event = EventEnvelopeV2(
            event_id=uuid4(),
            schema_version=2,
            occurred_at=datetime.now(UTC),
            correlation_id=uuid4(),
            payload=publication,
        )
        count += request_enrichment(conn, event)
    return {
        "requested": count,
        "scanned": len(rows),
        "next_after": rows[-1][0] if rows else after,
        "complete": len(rows) < limit,
    }


def apply_enrichment(conn, event, now=None):
    enriched = event.payload
    if not isinstance(enriched, PublicationV2) or enriched.source_type != "telegram":
        raise ValueError("expected Telegram publication enrichment")
    now = now or datetime.now(UTC)
    key = (enriched.source_id, enriched.external_id)
    # Match the ingestion lock order (source state before message state).
    conn.execute("SELECT 1 FROM telegram_source_state WHERE source_id=%s FOR UPDATE", (key[0],))
    current = conn.execute(
        "SELECT source_revision FROM telegram_message_state WHERE source_id=%s AND external_id=%s FOR UPDATE",
        key,
    ).fetchone()
    if current is None or current[0] != enriched.source_revision:
        return False
    raw = conn.execute(
        "SELECT payload FROM publications WHERE source_id=%s AND external_id=%s AND source_revision=%s",
        (*key, current[0]),
    ).fetchone()[0]
    immutable = [
        "source_id",
        "source_type",
        "external_id",
        "candidate_urls",
        "publication_url",
        "source_edited_at",
        "published_at",
        "discovered_at",
    ]
    value = enriched.model_dump(mode="json")
    if any(raw.get(field) != value.get(field) for field in immutable):
        raise ValueError("enrichment changed source identity")
    job_ids = {hirify_job_id(url) for url in raw.get("candidate_urls", [])} - {None}
    if len(job_ids) != 1 or hirify_job_id(enriched.application_url) not in job_ids:
        raise ValueError("enrichment changed linked vacancy")
    value.update(source_revision=current[0] + 1, content_hash=None)
    publication = PublicationV2.model_validate_json(json.dumps(value))
    sequence = conn.execute(
        "INSERT INTO publications(source_id,external_id,source_revision,content_hash,payload) VALUES(%s,%s,%s,%s,%s) RETURNING ingest_sequence",
        (
            *key,
            publication.source_revision,
            publication.content_hash,
            Jsonb(publication.model_dump(mode="json")),
        ),
    ).fetchone()[0]
    conn.execute(
        "UPDATE publication_heads SET source_revision=%s WHERE source_id=%s AND external_id=%s",
        (publication.source_revision, *key),
    )
    # content_hash continues to describe the raw Telegram message.
    conn.execute(
        "UPDATE telegram_message_state SET source_revision=%s WHERE source_id=%s AND external_id=%s",
        (publication.source_revision, *key),
    )
    conn.execute(
        "UPDATE source_cursors SET ingest_sequence=GREATEST(ingest_sequence,%s) WHERE source_id=%s",
        (sequence, key[0]),
    )
    enqueue_event(
        conn,
        "publication.observed",
        EventEnvelopeV2(
            event_id=uuid4(),
            schema_version=2,
            occurred_at=now,
            correlation_id=event.correlation_id,
            payload=publication,
        ),
    )
    return True


class EnrichmentProcessor:
    def __init__(self, config):
        self.config = config

    def handle(self, conn, event):
        if any(
            s.id == event.payload.source_id and s.enabled and s.collection_reviewed
            for s in self.config.sources
        ):
            apply_enrichment(conn, event)
