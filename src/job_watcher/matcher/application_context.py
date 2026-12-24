"""Match-owned provenance manifests linking an evaluation to its exact API input."""

from hashlib import sha256
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.applications import (
    ApplicationContext,
    ApplicationContextV2,
    ContentReferenceV2,
    source_content_reference,
)
from job_watcher.contracts.events import EventEnvelope, EventEnvelopeV2
from job_watcher.contracts.content import VacancyContent
from job_watcher.contracts.semantic import EvaluationV4, EvaluationV6
from job_watcher.infrastructure.outbox import enqueue_event


def record_source_content(conn, content):
    metadata = (
        content.model_dump(mode="json", exclude={"text"})
        if isinstance(content, VacancyContent)
        else {"origin": "hirify_api"}
    )
    ref = (
        ContentReferenceV2(
            origin=content.origin,
            canonical_url=content.application_url,
            sha256=sha256(content.text.encode()).hexdigest(),
            source=content.source,
            quality=content.quality,
        )
        if isinstance(content, VacancyContent)
        else source_content_reference(content.text, content.application_url)
    )
    conn.execute(
        """INSERT INTO application_source_versions
        (canonical_url,content_sha256,text_body,fetched_at,original_url,content_metadata) VALUES(%s,%s,%s,%s,%s,%s)
        ON CONFLICT(canonical_url,content_sha256) DO UPDATE
        SET original_url=COALESCE(application_source_versions.original_url,EXCLUDED.original_url)""",
        (
            ref.canonical_url,
            ref.sha256,
            content.text,
            content.fetched_at,
            getattr(content, "original_url", None),
            Jsonb(metadata),
        ),
    )
    return ref


def pin_job_context(conn, vacancy_id, cache_key, canonical_url, text, fetched_at, metadata=None):
    from job_watcher.contracts.semantic import ApiVacancyContent

    metadata = metadata or {"origin": "hirify_api"}
    content = (
        VacancyContent.model_validate(
            {**metadata, "key": canonical_url, "text": text, "fetched_at": fetched_at}
        )
        if metadata.get("origin") != "hirify_api"
        else ApiVacancyContent(application_url=canonical_url, text=text, fetched_at=fetched_at)
    )
    ref = record_source_content(conn, content)
    conn.execute(
        """INSERT INTO codex_job_context(job_id,canonical_url,content_sha256,fetched_at,original_url,content_metadata)
        SELECT j.job_id,s.canonical_url,s.content_sha256,s.fetched_at,s.original_url,%s
        FROM codex_jobs j CROSS JOIN application_source_versions s
        WHERE j.vacancy_id=%s AND j.cache_key=%s AND s.canonical_url=%s AND s.content_sha256=%s
        ON CONFLICT(job_id) DO UPDATE
        SET original_url=COALESCE(EXCLUDED.original_url,codex_job_context.original_url),
        canonical_url=EXCLUDED.canonical_url,content_sha256=EXCLUDED.content_sha256,
        fetched_at=EXCLUDED.fetched_at,content_metadata=EXCLUDED.content_metadata""",
        (Jsonb(metadata), vacancy_id, cache_key, ref.canonical_url, ref.sha256),
    )


def publish_application_context(conn, evaluation, text, content_metadata, now):
    details = content_metadata.get("content_metadata") or {"origin": "hirify_api"}
    if details.get("quality", "complete") != "complete":
        return None
    general = details.get("origin") != "hirify_api"
    reference = (
        ContentReferenceV2(
            origin=details["origin"],
            canonical_url=content_metadata["canonical_url"],
            sha256=sha256(text.encode()).hexdigest(),
            source=details.get("source"),
            quality=details.get("quality", "complete"),
        )
        if general
        else source_content_reference(text, content_metadata["canonical_url"])
    )
    context = (ApplicationContextV2 if general else ApplicationContext)(
        vacancy_id=evaluation.vacancy_id,
        vacancy_version=evaluation.vacancy_version,
        content=reference,
        fetched_at=content_metadata["fetched_at"],
        original_url=content_metadata.get("original_url"),
    )
    inserted = conn.execute(
        """INSERT INTO application_contexts VALUES(%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING vacancy_id""",
        (context.vacancy_id, context.vacancy_version, Jsonb(context.model_dump(mode="json"))),
    ).fetchone()
    if inserted:
        enqueue_event(
            conn,
            "vacancy.application-context.ready",
            (EventEnvelopeV2 if general else EventEnvelope)(
                event_id=uuid4(),
                schema_version=2 if general else 1,
                occurred_at=now,
                correlation_id=uuid4(),
                payload=context,
            ),
        )
    return context


def publish_job_context(conn, evaluation, cache_key, now):
    row = conn.execute(
        """SELECT j.text_body,c.canonical_url,c.fetched_at,c.original_url,c.content_metadata
        FROM codex_jobs j JOIN codex_job_context c USING(job_id)
        WHERE j.vacancy_id=%s AND j.cache_key=%s""",
        (evaluation.vacancy_id, cache_key),
    ).fetchone()
    if row:
        return publish_application_context(
            conn,
            evaluation,
            row[0],
            dict(
                canonical_url=row[1],
                fetched_at=row[2],
                original_url=row[3],
                content_metadata=row[4],
            ),
            now,
        )
    return None


def backfill_application_contexts(conn, limit, after, now):
    from .repository import current_observations

    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("invalid application context page")
    rows = conn.execute(
        """SELECT v.vacancy_id,l.input_fingerprint,l.payload FROM vacancies v
        JOIN live_evaluations l ON l.vacancy_id=v.vacancy_id AND l.vacancy_version=v.current_version
        WHERE (%s::uuid IS NULL OR v.vacancy_id>%s) ORDER BY v.vacancy_id LIMIT %s""",
        (after, after, limit),
    ).fetchall()
    published = 0
    for ident, fingerprint, payload in rows:
        metadata = sorted(
            (p.source_id, p.external_id, p.content_hash) for p in current_observations(conn, ident)
        )
        for key, text in conn.execute(
            "SELECT cache_key,text_body FROM codex_jobs WHERE vacancy_id=%s AND state='succeeded'",
            (ident,),
        ).fetchall():
            if sha256((key + json.dumps(metadata)).encode()).hexdigest() != fingerprint:
                continue
            evaluation = (
                EvaluationV6 if "preference_revisions" in payload else EvaluationV4
            ).model_validate_json(json.dumps(payload))
            source = conn.execute(
                "SELECT fetched_at FROM api_vacancy_content WHERE application_url=%s AND text_body=%s",
                (evaluation.application_url, text),
            ).fetchone()
            if source:
                pin_job_context(conn, ident, key, evaluation.application_url, text, source[0])
                published += int(publish_job_context(conn, evaluation, key, now) is not None)
            break
    return dict(
        examined=len(rows),
        published=published,
        next_after=str(rows[-1][0]) if rows else str(after) if after else None,
        complete=len(rows) < limit,
    )
