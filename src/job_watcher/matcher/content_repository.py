"""Matcher-owned current content, publication requests and immutable outcomes."""

from datetime import datetime, timedelta
from typing import NamedTuple
from uuid import NAMESPACE_URL, uuid4, uuid5

from psycopg.types.json import Jsonb

from job_watcher.contracts.content import (
    DescriptionRequest,
    DescriptionRequestV2,
    DescriptionResultV2,
    PublicationReference,
    VacancyContent,
)
from job_watcher.contracts.events import EventEnvelope, EventEnvelopeV2
from job_watcher.domain.job_links import canonical_job_link, telegram_post_reference
from job_watcher.infrastructure.outbox import enqueue_event


class ContentSnapshot(NamedTuple):
    text: str
    fetched_at: object
    metadata: dict


def load_content(conn, key, *, allow_general=False):
    if key is None:
        return None
    if allow_general:
        from job_watcher.web_reader.hirify_normalization import hirify_job_id

        ident = hirify_job_id(key)
        if ident:
            prefix = f"https://hirify.me/jobs/{ident}"
            cached = conn.execute(
                """SELECT text_body,fetched_at,application_url FROM api_vacancy_content
                WHERE application_url IN (%s,%s) OR application_url LIKE %s
                ORDER BY fetched_at DESC,application_url LIMIT 1""",
                (prefix, prefix + "/", prefix + "-%"),
            ).fetchone()
            if cached:
                return ContentSnapshot(
                    cached[0],
                    cached[1],
                    {"origin": "hirify_api", "key": cached[2], "quality": "complete"},
                )
    if allow_general:
        row = conn.execute(
            """SELECT d.text_body,d.fetched_at,d.metadata FROM vacancy_descriptions d
            WHERE d.content_key=%s OR d.content_key=(SELECT content_key FROM content_url_aliases WHERE alias_url=%s)
            ORDER BY CASE WHEN d.origin='original_page' AND d.quality='complete' THEN 3
              WHEN d.quality='complete' THEN 2
              WHEN d.quality='post_fallback' THEN 1 ELSE 0 END DESC,d.fetched_at DESC,
              (d.content_key=%s) DESC LIMIT 1""",
            (key, key, key),
        ).fetchone()
        if row:
            return ContentSnapshot(*row)
    row = conn.execute(
        "SELECT text_body,fetched_at FROM api_vacancy_content WHERE application_url=%s", (key,)
    ).fetchone()
    return (
        ContentSnapshot(*row, {"origin": "hirify_api", "key": key, "quality": "complete"})
        if row
        else None
    )


def retrieval_live(conn, key, now, *, recovery=True):
    """A description request for ``key`` may still deliver content.

    Without ``recovery`` only in-flight work counts (pending, or a retry that is
    still scheduled); with it, a transient failure awaiting automatic recovery too.
    """
    from .retrieval_recovery import live_request_sql

    if not key:
        return False
    return bool(
        conn.execute(
            "SELECT 1 FROM description_requests d WHERE d.target_url=%(url)s AND "
            + live_request_sql(now="%(now)s::timestamptz", recovery=recovery)
            + " LIMIT 1",
            dict(url=key, now=now),
        ).fetchone()
    )


def record_content(conn, content, now):
    content = VacancyContent.model_validate_json(content.model_dump_json())
    old = conn.execute(
        "SELECT origin,quality,fetched_at,metadata FROM vacancy_descriptions WHERE content_key=%s FOR UPDATE",
        (content.key,),
    ).fetchone()
    if old:
        previous = old[3].get("source")
        current = content.source.model_dump(mode="json") if content.source else None
        same_post = bool(
            previous
            and current
            and all(previous[k] == current[k] for k in ("source_id", "external_id"))
        )
        if same_post and current["source_revision"] < previous["source_revision"]:
            return False
        revised_post = (
            same_post
            and current["source_revision"] > previous["source_revision"]
            and old[0] == content.origin == "telegram_post"
        )
        priority = {
            ("original_page", "complete"): 3,
            ("original_page", "fragment"): 0,
            ("telegram_post", "complete"): 2,
            ("telegram_post", "post_fallback"): 1,
            ("telegram_post", "fragment"): 0,
        }
        if not revised_post and (
            old[2] > content.fetched_at
            or priority[old[0], old[1]] > priority[content.origin, content.quality]
        ):
            return False
    metadata = content.model_dump(mode="json", exclude={"text"})
    conn.execute(
        """INSERT INTO vacancy_descriptions VALUES(%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(content_key) DO UPDATE SET origin=EXCLUDED.origin,text_body=EXCLUDED.text_body,
        content_sha256=EXCLUDED.content_sha256,fetched_at=EXCLUDED.fetched_at,
        quality=EXCLUDED.quality,metadata=EXCLUDED.metadata""",
        (
            content.key,
            content.origin,
            content.text,
            content.content_sha256,
            content.fetched_at,
            content.quality,
            Jsonb(metadata),
        ),
    )
    return True


def discovery_scope(url):
    """Post/shortlink targets carry versioned link discovery with expiring evidence."""
    from urllib.parse import urlsplit
    from job_watcher.web_reader.readable_pages import post_identifier

    return post_identifier(url) is not None or urlsplit(url).hostname == "lnkd.in"


def lock_description_slot(conn, ref, url):
    """Serialize every request/replay decision for one exact source slot."""
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        (f"description-slot:{ref.source_id}:{ref.external_id}:{ref.source_revision}:{url}",),
    )


def request_description(
    conn,
    publication,
    vacancy_id,
    url,
    now,
    *,
    notify=False,
    force=False,
    parent=None,
    extraction_version=None,
    discovery_cache_ttl_seconds=900,
):
    url = canonical_job_link(url)
    if url is None:
        raise ValueError("description URL is not a job/post candidate")
    ref = PublicationReference.of(publication)
    discovery = discovery_scope(url)
    lock_description_slot(conn, ref, url)
    old = conn.execute(
        """SELECT request_id,source_hash,state,payload,result,updated_at,requested_at FROM description_requests
        WHERE source_id=%s AND external_id=%s AND source_revision=%s AND target_url=%s FOR UPDATE""",
        (ref.source_id, ref.external_id, ref.source_revision, url),
    ).fetchone()
    extraction_version = (
        extraction_version
        or (old[3].get("extraction_version") if old else None)
        or "linkedin-discovery-v1"
    )
    if old:
        if old[1] != ref.content_hash:
            raise ValueError("same source revision has different content")
        # Expiry is evaluated on demand from the original observation time;
        # cache rebinding must not extend freshness. Failures use explicit retry
        # policy/force, and pending work cannot churn generations on a read.
        refresh = force
        if discovery and old[2] in {"fetched", "cached", "listing", "discovery"}:
            prior = old[4] or {}
            observed = (prior.get("discovery") or {}).get("observed_at") or (
                prior.get("content") or {}
            ).get("fetched_at")
            observed = datetime.fromisoformat(observed) if observed else old[5]
            expires = observed + timedelta(seconds=discovery_cache_ttl_seconds)
            # One expiry refresh per stale observation: a request issued after expiry
            # that still returned this observation (a cache hit) cannot loop.
            refresh = refresh or (now >= expires and old[6] < expires)
            refresh = refresh or old[3].get("extraction_version") != extraction_version
        # In-flight work is never re-issued, even when forced: automated callers force
        # on every cycle, and a new generation would discard the pending result.
        if not refresh or old[2] in {"pending", "retrying"}:
            return old[0]
    ident = (
        uuid4()
        if old
        else uuid5(
            NAMESPACE_URL,
            f"description:{ref.source_id}:{ref.external_id}:{ref.source_revision}:{ref.content_hash}:{url}",
        )
    )
    generation = 0
    if discovery:
        scope_parent = parent or ref
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            ("discovery:" + ref.source_id + ":" + scope_parent.external_id + ":" + url,),
        )
        head = conn.execute(
            "SELECT generation FROM link_discovery_heads WHERE source_id=%s AND parent_external_id=%s AND scope_url=%s FOR UPDATE",
            (ref.source_id, scope_parent.external_id, url),
        ).fetchone()
        generation = head[0] + 1 if head else 1
        conn.execute(
            """INSERT INTO link_discovery_heads(source_id,parent_external_id,scope_url,parent_revision,parent_hash,
                     generation,request_id,status,updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s,'pending',%s)
                     ON CONFLICT(source_id,parent_external_id,scope_url) DO UPDATE SET parent_revision=EXCLUDED.parent_revision,
                     parent_hash=EXCLUDED.parent_hash,generation=EXCLUDED.generation,request_id=EXCLUDED.request_id,status='pending',updated_at=EXCLUDED.updated_at""",
            (
                ref.source_id,
                scope_parent.external_id,
                url,
                scope_parent.source_revision,
                scope_parent.content_hash,
                generation,
                ident,
                now,
            ),
        )
    request = (DescriptionRequestV2 if discovery else DescriptionRequest)(
        request_id=ident,
        publication=ref,
        target_url=url,
        parent=parent,
        notify=notify,
        force=force,
        **(
            dict(retrieval_generation=generation, extraction_version=extraction_version)
            if discovery
            else {}
        ),
    )
    if old:
        conn.execute(
            "UPDATE description_requests SET request_id=%s,state='pending',payload=%s,result=NULL,updated_at=%s,requested_at=%s,retrieval_generation=%s WHERE request_id=%s",
            (ident, Jsonb(request.model_dump(mode="json")), now, now, generation, old[0]),
        )
    else:
        conn.execute(
            "INSERT INTO description_requests(request_id,vacancy_id,source_id,external_id,source_revision,source_hash,target_url,state,payload,result,created_at,updated_at,retrieval_generation,requested_at) VALUES(%s,%s,%s,%s,%s,%s,%s,'pending',%s,NULL,%s,%s,%s,%s)",
            (
                ident,
                vacancy_id,
                ref.source_id,
                ref.external_id,
                ref.source_revision,
                ref.content_hash,
                url,
                Jsonb(request.model_dump(mode="json")),
                now,
                now,
                generation,
                now,
            ),
        )
    route = (
        "telegram.reference.requested"
        if telegram_post_reference(url)
        else "vacancy.description.requested"
    )
    enqueue_event(
        conn,
        route,
        (EventEnvelopeV2 if discovery else EventEnvelope)(
            event_id=ident,
            schema_version=2 if discovery else 1,
            occurred_at=now,
            correlation_id=uuid4(),
            payload=request,
        ),
    )
    return ident


def current_reference(conn, reference):
    row = conn.execute(
        "SELECT source_revision,content_hash FROM observations WHERE source_id=%s AND external_id=%s ORDER BY source_revision DESC LIMIT 1",
        (reference.source_id, reference.external_id),
    ).fetchone()
    if not row or row != (reference.source_revision, reference.content_hash):
        return False
    member = conn.execute(
        """SELECT l.active,l.parent_revision,l.parent_hash,p.source_revision,p.content_hash
        FROM opportunity_links l JOIN source_post_heads p ON p.source_id=l.source_id
        AND p.external_id=l.parent_external_id WHERE l.source_id=%s AND l.external_id=%s""",
        (reference.source_id, reference.external_id),
    ).fetchone()
    return member is None or bool(member[0] and member[1:3] == member[3:5])


def accept_description_result(conn, result, now):
    row = conn.execute(
        "SELECT source_id,external_id,source_revision,source_hash,target_url,state,result,retrieval_generation,payload FROM description_requests WHERE request_id=%s FOR UPDATE",
        (result.request_id,),
    ).fetchone()
    if row is None:
        return False
    ref = result.publication
    if row[7] and (
        not isinstance(result, DescriptionResultV2)
        or result.retrieval_generation != row[7]
        or result.extraction_version != row[8].get("extraction_version")
    ):
        return False
    if isinstance(result, DescriptionResultV2):
        from .discovery_repository import current_generation

        if not current_generation(conn, result):
            return False
    if tuple(row[:5]) != (
        ref.source_id,
        ref.external_id,
        ref.source_revision,
        ref.content_hash,
        result.target_url,
    ):
        raise ValueError("retrieval result differs from its exact request")
    if row[5] in {"fetched", "cached", "listing", "discovery", "superseded"} or row[
        6
    ] == result.model_dump(mode="json"):
        return False
    if not current_reference(conn, ref):
        conn.execute(
            "UPDATE description_requests SET state='superseded',updated_at=%s WHERE request_id=%s",
            (now, result.request_id),
        )
        return False
    if result.retry_after and row[6]:
        from datetime import datetime

        previous_retry = row[6].get("retry_after")
        if (
            row[5] == "retrying"
            and previous_retry
            and row[6].get("error_code") == result.error_code
            and datetime.fromisoformat(previous_retry) > result.retry_after
        ):
            return False
    state = "retrying" if result.outcome == "failed" and result.retry_after else result.outcome
    if result.content:
        key = (
            canonical_job_link(result.content.key)
            if result.content.origin == "original_page"
            else result.content.key
        )
        permitted = {canonical_job_link(result.target_url)} | {
            canonical_job_link(u) for u in result.redirects
        }
        if result.content.origin == "original_page" and key not in permitted:
            raise ValueError("retrieval content URL has no verified request/redirect provenance")
        record_content(conn, result.content, now)
        if result.content.origin == "original_page":
            for alias in permitted - {None, key}:
                conn.execute(
                    "INSERT INTO content_url_aliases VALUES(%s,%s,%s) ON CONFLICT(alias_url) DO UPDATE SET content_key=EXCLUDED.content_key,verified_at=EXCLUDED.verified_at",
                    (alias, result.content.key, now),
                )
    conn.execute(
        "UPDATE description_requests SET state=%s,result=%s,updated_at=%s WHERE request_id=%s",
        (state, Jsonb(result.model_dump(mode="json")), now, result.request_id),
    )
    return True


def content_for_publication(conn, publication, *, allow_general=False):
    from .live_processor import application_link

    url = application_link(publication)
    return load_content(
        conn,
        canonical_job_link(url)
        if url
        else f"telegram:{publication.source_id}:{publication.external_id}",
        allow_general=allow_general,
    )
