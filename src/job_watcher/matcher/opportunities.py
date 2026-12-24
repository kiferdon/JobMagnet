"""Matcher-owned opportunities; raw digest parents never become synthetic jobs."""

from dataclasses import dataclass
from hashlib import sha256
import json
import re
from uuid import NAMESPACE_URL, uuid5

from psycopg.types.json import Jsonb

from job_watcher.contracts.content import PublicationReference, VacancyContent
from job_watcher.contracts.events import EventEnvelopeV3
from job_watcher.contracts.live import PublicationV2
from job_watcher.domain.job_links import canonical_job_link
from job_watcher.domain.post_triage import triage_post, MULTIPLE
from job_watcher.infrastructure.outbox import enqueue_event
from .content_repository import (
    current_reference,
    discovery_scope,
    load_content,
    record_content,
    request_description,
)
from .admission_repository import REMOVED_CODES
from .repository import observe, current_observations


def url_identity(url):
    return json.dumps(["url", url], ensure_ascii=False, separators=(",", ":"))


def identity_for_link(conn, link):
    row = conn.execute(
        "SELECT vacancy_id FROM vacancy_identity_aliases WHERE canonical_key=%s",
        (url_identity(link),),
    ).fetchone()
    return row[0] if row else None


def preferred_application_url(conn, vacancy_id):
    """Return a current job binding, including its verified final job URL."""
    from job_watcher.domain.job_links import candidate_job_link, telegram_post_reference

    publications = current_observations(conn, vacancy_id)
    identities = set()
    for pub in publications:
        key = content_key_for(conn, pub)
        content = load_content(conn, key, allow_general=True)
        candidates = []
        if content and content.metadata.get("origin") in {"original_page", "hirify_api"}:
            candidates.extend([content.metadata.get("job_url"), content.metadata.get("key")])
        candidates.extend([key, pub.application_url])
        for url in candidates:
            if url and (link := candidate_job_link(url, job_context=True)):
                if not telegram_post_reference(link):
                    identities.add(link)
                    break
    return next(iter(identities)) if len(identities) == 1 else None


def content_key_for(conn, publication):
    row = conn.execute(
        "SELECT content_key FROM opportunity_links WHERE source_id=%s AND external_id=%s AND active",
        (publication.source_id, publication.external_id),
    ).fetchone()
    return canonical_content_key(
        conn,
        row[0]
        if row
        else (
            canonical_job_link(publication.application_url)
            if publication.application_url
            else f"telegram:{publication.source_id}:{publication.external_id}"
        ),
    )


def canonical_content_key(conn, key):
    from job_watcher.web_reader.hirify_normalization import hirify_job_id

    if hirify_job_id(key):
        cached = load_content(conn, key, allow_general=True)
        if cached and cached.metadata.get("origin") == "hirify_api":
            return cached.metadata["key"]
    row = conn.execute(
        "SELECT content_key FROM content_url_aliases WHERE alias_url=%s", (key,)
    ).fetchone()
    return row[0] if row else key


def register_alias(conn, url, vacancy_id):
    if url and (key := canonical_job_link(url)):
        conn.execute(
            "INSERT INTO vacancy_identity_aliases VALUES(%s,%s) ON CONFLICT DO NOTHING",
            (url_identity(key), vacancy_id),
        )


@dataclass(frozen=True)
class OpportunityBatch:
    items: tuple = ()
    affected: tuple = ()
    repeated: bool = False


def prepare_opportunities(
    conn, publication, settings, now, *, segmentation=None, discovered_links=None
):
    """Fence parent revisions and retain every locally identified job/link."""
    key = (publication.source_id, publication.external_id)
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (json.dumps(["post", *key]),)
    )
    old = conn.execute(
        "SELECT source_revision,content_hash,kind FROM source_post_heads WHERE source_id=%s AND external_id=%s FOR UPDATE",
        key,
    ).fetchone()
    if old:
        if old[0] > publication.source_revision:
            return OpportunityBatch()
        if old[0] == publication.source_revision:
            if old[1] != publication.content_hash:
                raise ValueError("conflicting source post revision")
            if segmentation is None and discovered_links is None:
                return OpportunityBatch()
    triage = triage_post(
        publication.text,
        discovered_links
        if discovered_links is not None
        else [
            *([publication.application_url] if publication.application_url else []),
            *publication.candidate_urls,
        ],
    )
    kind, spans = triage.kind, triage.spans
    if discovered_links is not None:
        kind = "multiple" if len(triage.links) > 1 else "linked" if triage.links else "other"
        spans = ()
    if segmentation:
        kind = segmentation["classification"]
        spans = (
            tuple((s["start"], s["end"]) for s in segmentation["spans"])
            if kind == "multiple"
            else ()
        )
    ambiguous = kind == "uncertain" and not triage.links and bool(MULTIPLE.search(publication.text))
    unresolved = bool(segmentation and kind in {"other", "uncertain"})
    exhausted = discovered_links is not None and not triage.links
    container = len(triage.links) > 1 or len(spans) > 1 or ambiguous or unresolved or exhausted
    conn.execute(
        """INSERT INTO source_post_heads VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(source_id,external_id) DO UPDATE SET source_revision=EXCLUDED.source_revision,content_hash=EXCLUDED.content_hash,
        payload=EXCLUDED.payload,kind=EXCLUDED.kind,container=EXCLUDED.container,discovery_container=false,processing_error=EXCLUDED.processing_error,updated_at=EXCLUDED.updated_at""",
        (
            *key,
            publication.source_revision,
            publication.content_hash,
            Jsonb(publication.model_dump(mode="json")),
            kind,
            container,
            "listing_link_cycle"
            if exhausted
            else segmentation.get("error_code")
            if segmentation
            else None,
            now,
        ),
    )
    prior = conn.execute(
        """SELECT DISTINCT o.vacancy_id FROM opportunity_links l JOIN observation_heads h USING(source_id,external_id)
        JOIN observations o USING(source_id,external_id,source_revision) WHERE l.source_id=%s AND l.parent_external_id=%s AND l.active""",
        key,
    ).fetchall()
    # Legacy observations can predate the opportunity graph. Include their
    # identity so retiring a raw container emits the normal processing fence.
    if container:
        prior.extend(
            conn.execute(
                "SELECT o.vacancy_id FROM observation_heads h JOIN observations o "
                "USING(source_id,external_id,source_revision) "
                "WHERE h.source_id=%s AND h.external_id=%s",
                key,
            ).fetchall()
        )
    # A same-revision re-prepare (listing/segmentation) does not own discovery
    # bindings; only a new parent revision retires them with their generation.
    conn.execute(
        "UPDATE opportunity_links SET active=false,updated_at=%s WHERE source_id=%s AND parent_external_id=%s AND (kind<>'discovery' OR parent_revision<>%s)",
        (now, *key, publication.source_revision),
    )
    if exhausted:
        return OpportunityBatch(affected=tuple(r[0] for r in prior))
    if ambiguous or unresolved:
        if settings.structural_triage and segmentation is None:
            from .post_segmentation import queue_segmentation

            queue_segmentation(conn, publication, now)
        else:
            conn.execute(
                "UPDATE source_post_heads SET processing_error=%s WHERE source_id=%s AND external_id=%s",
                (
                    (segmentation or {}).get("error_code")
                    or ("post_triage_other" if kind == "other" else "post_triage_uncertain"),
                    *key,
                ),
            )
        return OpportunityBatch(affected=tuple(r[0] for r in prior))
    # Only explicit local sections are split without a model. Link digests retain
    # one opportunity per link; the full digest body is never a job description.
    entries = []
    if spans:
        assigned = set()
        for a, b in spans:
            text = publication.text[a:b]
            local = triage_post(
                text, [u.rstrip(").,;") for u in re.findall(r"https?://[^\s<>]+", text)]
            ).links
            from job_watcher.web_reader.hirify_normalization import hirify_job_id

            local_ids = {ident for u in local if (ident := hirify_job_id(u)) is not None}
            links = {
                u
                for u in triage.links
                if u in local or (hirify_job_id(u) is not None and hirify_job_id(u) in local_ids)
            }
            assigned.update(links)
            if triage.shared_span and a >= triage.shared_span[1]:
                text = publication.text[slice(*triage.shared_span)] + text
            if links:
                entries.extend((link, text, (a, b)) for link in sorted(links))
            else:
                entries.append((None, text, (a, b)))
        # Hidden buttons have no retained text offsets. Keep their links as
        # independent candidates instead of dropping a possible text-only job.
        entries.extend(
            (link, publication.text, None) for link in triage.links if link not in assigned
        )
    elif triage.links:
        entries = [(link, publication.text, None) for link in triage.links]
    else:
        entries = [(None, publication.text, None)]
    items = []
    for link, text, span in entries:
        external = publication.external_id
        if container:
            suffix = sha256((link or f"span:{span[0]}").encode()).hexdigest()[:32]
            external = publication.external_id[:460] + ":job:" + suffix
        content_key = link or f"telegram:{publication.source_id}:{external}"
        alias_id = identity_for_link(conn, link) if link else None
        if alias_id:
            # A Telegram source-post reference may point to a job with a different
            # original URL (or an opaque bot key). Reuse its current binding.
            known = conn.execute(
                "SELECT content_key FROM opportunity_links l JOIN observation_heads h USING(source_id,external_id) JOIN observations o USING(source_id,external_id,source_revision) WHERE o.vacancy_id=%s AND l.active ORDER BY (l.content_key=%s) DESC,l.content_key LIMIT 1",
                (alias_id, link),
            ).fetchone()
            if known:
                content_key = canonical_content_key(conn, known[0])
        app = content_key if not content_key.startswith("telegram:") and link else None
        data = publication.model_dump(mode="json", exclude={"content_hash"})
        data.update(
            external_id=external,
            application_url=app,
            candidate_urls=[app] if app else [],
            text=text,
        )
        child = PublicationV2.model_validate_json(json.dumps(data))
        previous = conn.execute(
            "SELECT o.source_revision,o.content_hash FROM observation_heads h JOIN observations o USING(source_id,external_id,source_revision) WHERE h.source_id=%s AND h.external_id=%s",
            (child.source_id, child.external_id),
        ).fetchone()
        if previous:
            # Discovery can refine a matcher observation while the raw reader
            # revision stays fixed. Its immutable history needs its own revision.
            revision = (
                previous[0] + 1
                if previous[1] != child.content_hash
                or (old and old[0] < publication.source_revision)
                else previous[0]
            )
            child = child.model_copy(
                update={"source_revision": max(child.source_revision, revision)}
            )
        conn.execute(
            """INSERT INTO opportunity_links VALUES(%s,%s,%s,%s,%s,%s,true,%s,%s)
            ON CONFLICT(source_id,external_id) DO UPDATE SET parent_revision=EXCLUDED.parent_revision,parent_hash=EXCLUDED.parent_hash,
            content_key=EXCLUDED.content_key,active=true,kind=EXCLUDED.kind,updated_at=EXCLUDED.updated_at,
            discovery_container=opportunity_links.discovery_container
              AND opportunity_links.parent_revision=EXCLUDED.parent_revision""",
            (
                child.source_id,
                child.external_id,
                publication.external_id,
                publication.source_revision,
                publication.content_hash,
                content_key,
                "digest" if container else kind,
                now,
            ),
        )
        identity = (
            url_identity(link)
            if link
            else (
                url_identity(publication.publication_url)
                if not container and canonical_job_link(publication.publication_url)
                else None
            )
        )
        observed = observe(conn, child, identity_key=identity)
        if observed:
            vacancy_id, version, pubs = observed
            register_alias(conn, link, vacancy_id)
            if not container:
                register_alias(conn, publication.publication_url, vacancy_id)
            if not link and settings.telegram_text and text.strip() and len(text) <= 150000:
                install_post_content(
                    conn,
                    child,
                    content_key,
                    now,
                    parent=PublicationReference.of(publication),
                    quality="complete"
                    if not span and triage_post(text, []).informative
                    else "fragment",
                )
            items.append((child, vacancy_id, version, pubs, container or bool(alias_id)))
    return OpportunityBatch(tuple(items), tuple(r[0] for r in prior), container)


def install_post_content(conn, publication, key, now, *, parent=None, quality="post_fallback"):
    content = VacancyContent(
        origin="telegram_post",
        key=key,
        text=publication.text,
        fetched_at=now,
        source=PublicationReference.of(publication),
        parent=parent,
        source_url=publication.publication_url,
        job_url=publication.application_url,
        quality=quality,
    )
    if record_content(conn, content, now):
        if quality != "post_fallback" and (
            alias := canonical_job_link(publication.publication_url)
        ):
            conn.execute(
                "INSERT INTO content_url_aliases VALUES(%s,%s,%s) ON CONFLICT(alias_url) DO UPDATE SET content_key=EXCLUDED.content_key,verified_at=EXCLUDED.verified_at",
                (alias, key, now),
            )
        publish_content(conn, content, now)


def publish_content(conn, content, now):
    from .application_context import record_source_content

    record_source_content(conn, content)
    ident = uuid5(
        NAMESPACE_URL,
        "content:"
        + sha256(json.dumps(content.model_dump(mode="json"), sort_keys=True).encode()).hexdigest(),
    )
    if conn.execute("SELECT 1 FROM outbox WHERE event_id=%s", (ident,)).fetchone():
        return
    enqueue_event(
        conn,
        "vacancy.content.ready",
        EventEnvelopeV3(
            event_id=ident, schema_version=3, occurred_at=now, correlation_id=ident, payload=content
        ),
    )


def post_fallback_quality(conn, publication):
    """Permit only coherent single-job fallback, never an unbound container body."""
    triage = triage_post(
        publication.text,
        [
            *publication.candidate_urls,
            *[u.rstrip(").,;") for u in re.findall(r"https?://[^\s<>]+", publication.text)],
        ],
    )
    if not triage.informative or triage.kind == "multiple" or MULTIPLE.search(publication.text):
        return None
    parent = conn.execute(
        "SELECT p.container,p.payload->>'text' FROM opportunity_links l "
        "JOIN source_post_heads p ON p.source_id=l.source_id "
        "AND p.external_id=l.parent_external_id "
        "WHERE l.source_id=%s AND l.external_id=%s AND l.active",
        (publication.source_id, publication.external_id),
    ).fetchone()
    if parent and parent[0] and parent[1] == publication.text:
        return None
    return "post_fallback"


def ensure_content(conn, vacancy_id, publications, settings, now, *, notify=False, force=False):
    for pub in publications:
        key = content_key_for(conn, pub)
        if key.startswith("telegram:"):
            continue
        # Cached post content does not end discovery: request_description decides
        # expiry/version refresh and otherwise returns its current request.
        if (
            not force
            and not (settings.follow_links and discovery_scope(key))
            and load_content(conn, key, allow_general=True)
        ):
            continue
        if not settings.follow_links:
            if (
                settings.telegram_text
                and settings.fallback_to_post
                and pub.text.strip()
                and len(pub.text) <= 150000
            ):
                if post_fallback_quality(conn, pub):
                    install_post_content(conn, pub, key, now)
            continue
        # One current source owns a missing URL fetch. Its completion wakes all
        # current associations; a removed owner cannot prevent another source.
        pending = conn.execute(
            "SELECT source_id,external_id,source_revision,source_hash FROM description_requests WHERE target_url=%s AND state IN ('pending','retrying')",
            (key,),
        ).fetchall()
        if not force and any(
            current_reference(
                conn,
                PublicationReference(source_id=s, external_id=e, source_revision=r, content_hash=h),
            )
            for s, e, r, h in pending
        ):
            continue
        request_description(
            conn,
            pub,
            vacancy_id,
            key,
            now,
            notify=notify,
            parent=parent_reference(conn, pub),
            force=force,
            extraction_version=settings.extraction_fingerprint,
            discovery_cache_ttl_seconds=settings.discovery_cache_ttl_seconds,
        )


def parent_reference(conn, pub):
    row = conn.execute(
        "SELECT parent_external_id,parent_revision,parent_hash FROM opportunity_links WHERE source_id=%s AND external_id=%s",
        (pub.source_id, pub.external_id),
    ).fetchone()
    return (
        PublicationReference(
            source_id=pub.source_id, external_id=row[0], source_revision=row[1], content_hash=row[2]
        )
        if row
        else None
    )


def vacancies_for_key(conn, key):
    return {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT o.vacancy_id FROM opportunity_links l JOIN observation_heads h USING(source_id,external_id) JOIN observations o USING(source_id,external_id,source_revision) WHERE l.active AND l.content_key=%s",
            (key,),
        ).fetchall()
    }


def process_result(conn, result, settings, now, *, exclude_removed=False):
    from .content_repository import accept_description_result

    if not accept_description_result(conn, result, now):
        return set()
    ids = vacancies_for_key(conn, result.target_url)
    from job_watcher.contracts.content import DescriptionResultV2

    if isinstance(result, DescriptionResultV2):
        from .discovery_repository import apply_snapshot

        ids.update(apply_snapshot(conn, result, now))
        if result.outcome == "listing" and result.discovery is None:
            ids.update(expand_listing(conn, result, settings, now))
    elif result.outcome == "listing":
        ids.update(expand_listing(conn, result, settings, now))
    if result.content:
        if result.content.origin == "original_page":
            for ident in ids:
                for alias in [result.content.key, *result.redirects]:
                    register_alias(conn, alias, ident)
        publish_content(conn, result.content, now)
    elif (
        result.outcome == "failed"
        and not result.retry_after
        # A confirmed removal leaves nothing to assess; the post must not stand in for it.
        and not (exclude_removed and result.error_code in REMOVED_CODES)
        and settings.telegram_text
        and settings.fallback_to_post
    ):
        for ident in ids:
            for pub in current_observations(conn, ident):
                if (
                    content_key_for(conn, pub) == result.target_url
                    and post_fallback_quality(conn, pub)
                    and len(pub.text) <= 150000
                ):
                    install_post_content(conn, pub, result.target_url, now)
    return ids


def expand_listing(conn, result, settings, now):
    member = conn.execute(
        "SELECT parent_external_id,parent_revision FROM opportunity_links WHERE source_id=%s AND external_id=%s AND active",
        (result.publication.source_id, result.publication.external_id),
    ).fetchone()
    if member is None:
        return set()
    raw = conn.execute(
        "SELECT payload FROM source_post_heads WHERE source_id=%s AND external_id=%s AND source_revision=%s",
        (result.publication.source_id, *member),
    ).fetchone()
    if not raw:
        return set()
    pub = PublicationV2.model_validate_json(json.dumps(raw[0]))
    visited = {
        r[0]
        for r in conn.execute(
            "SELECT target_url FROM description_requests WHERE source_id=%s AND state='listing' AND payload->'parent'->>'external_id'=%s AND (payload->'parent'->>'source_revision')::bigint=%s",
            (pub.source_id, pub.external_id, pub.source_revision),
        ).fetchall()
    }
    links = {
        r[0]
        for r in conn.execute(
            "SELECT content_key FROM opportunity_links WHERE source_id=%s AND parent_external_id=%s AND active AND kind<>'discovery'",
            (pub.source_id, pub.external_id),
        ).fetchall()
    }
    links.update(canonical_job_link(u) for u in result.links)
    links.difference_update(visited | {None, result.target_url})
    batch = prepare_opportunities(conn, pub, settings, now, discovered_links=sorted(links))
    from .feed import capture_receipt, associate_receipts
    from types import SimpleNamespace

    ids = set(batch.affected)
    for child, ident, _, _, _ in batch.items:
        capture_receipt(conn, SimpleNamespace(payload=child, event_id=None))
        associate_receipts(conn, child, ident)
        ids.add(ident)
    return ids


def apply_segmentation(conn, config, publication, decision, now):
    row = conn.execute(
        "SELECT source_revision,content_hash FROM source_post_heads WHERE source_id=%s AND external_id=%s",
        (publication.source_id, publication.external_id),
    ).fetchone()
    if not row or row != (publication.source_revision, publication.content_hash):
        return
    from .live_processor import LiveMatcherProcessor
    from .feed import capture_receipt, associate_receipts
    from types import SimpleNamespace

    handler = LiveMatcherProcessor(
        config.profiles,
        config.aliases,
        scored=config.scored_monitoring,
        codex=config.codex,
        admission=config.admission,
        content=config.content,
    )
    batch = prepare_opportunities(conn, publication, config.content, now, segmentation=decision)
    ids = set(batch.affected)
    for pub, ident, _, _, _ in batch.items:
        capture_receipt(conn, SimpleNamespace(payload=pub, event_id=None))
        associate_receipts(conn, pub, ident)
        ids.add(ident)
    for ident in ids:
        handler.process_current(conn, ident, now, notify=False, refresh_policy=False)


def apply_ready_segmentations(conn, config, now):
    from .post_segmentation import segmentation_for

    for (raw,) in conn.execute(
        "SELECT payload FROM source_post_heads WHERE kind='uncertain' AND container AND processing_error IS NULL ORDER BY source_id,external_id"
    ).fetchall():
        pub = PublicationV2.model_validate_json(json.dumps(raw))
        decision = segmentation_for(conn, pub)
        if decision:
            apply_segmentation(conn, config, pub, decision, now)


def discover_retained(conn, config, now, *, limit=50, after=None):
    """Page only retained, unprepared raw posts; never import source history."""
    if not config.content.enabled:
        raise ValueError("content_disabled")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("invalid discovery page size")
    cursor = None
    if after:
        try:
            cursor = json.loads(after)
        except (ValueError, TypeError):
            raise ValueError("invalid discovery cursor") from None
        if (
            not isinstance(cursor, list)
            or len(cursor) != 2
            or any(not isinstance(x, str) or len(x) > 500 for x in cursor)
        ):
            raise ValueError("invalid discovery cursor")
    from .semantic_repository import _lock
    from .repository import register_profiles
    from .live_processor import LiveMatcherProcessor
    from .feed import capture_receipt, associate_receipts
    from types import SimpleNamespace

    _lock(conn)
    register_profiles(conn, config.profiles)
    rows = conn.execute(
        """WITH heads AS (SELECT DISTINCT ON(source_id,external_id) p.* FROM monitor_publications p
        ORDER BY source_id,external_id,source_revision DESC)
        SELECT h.source_id,h.external_id,h.payload FROM heads h
        LEFT JOIN opportunity_links l USING(source_id,external_id)
        WHERE (l.external_id IS NULL OR l.external_id=l.parent_external_id)
        AND NOT EXISTS(SELECT 1 FROM source_post_heads s WHERE s.source_id=h.source_id AND s.external_id=h.external_id)
        AND (%s::text IS NULL OR (h.source_id,h.external_id)>(%s,%s))
        ORDER BY h.source_id,h.external_id LIMIT %s""",
        (cursor[0] if cursor else None, *(cursor if cursor else [None, None]), limit),
    ).fetchall()
    handler = LiveMatcherProcessor(
        config.profiles,
        config.aliases,
        scored=config.scored_monitoring,
        codex=config.codex,
        admission=config.admission,
        content=config.content,
    )
    count = 0
    allowed = set(config.source_labels) or {
        s.id for s in config.sources if s.enabled and s.collection_reviewed
    }
    for source, external, raw in rows:
        if allowed and source not in allowed:
            continue
        pub = PublicationV2.model_validate_json(json.dumps(raw))
        batch = prepare_opportunities(conn, pub, config.content, now)
        ids = set(batch.affected)
        for child, ident, _, _, _ in batch.items:
            capture_receipt(conn, SimpleNamespace(payload=child, event_id=None))
            associate_receipts(conn, child, ident)
            ids.add(ident)
        for ident in ids:
            handler.process_current(conn, ident, now, notify=False, refresh_policy=False)
            conn.execute(
                "UPDATE codex_jobs SET notify=false WHERE vacancy_id=%s "
                "AND state IN ('pending','processing','waiting_content','content_unavailable')",
                (ident,),
            )
        count += len(batch.items)
    return dict(
        examined=len(rows),
        opportunities=count,
        next_after=json.dumps(list(rows[-1][:2])) if rows else after,
        complete=len(rows) < limit,
        notify=False,
    )
