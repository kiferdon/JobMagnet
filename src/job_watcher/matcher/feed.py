"""All accepted live publications, pending work and current scored vacancies."""

from hashlib import sha256
import re

from psycopg.types.json import Jsonb

from job_watcher.contracts.live import PublicationV2

from .retrieval_recovery import live_request_sql


def capture_receipt(conn, event):
    publication = event.payload
    if not isinstance(publication, PublicationV2):
        return
    key = (
        "p_"
        + sha256((publication.source_id + "\0" + publication.external_id).encode()).hexdigest()[:32]
    )
    conn.execute(
        """INSERT INTO monitor_publications
        (source_id,external_id,source_revision,event_id,pending_key,payload,vacancy_id)
        VALUES(%s,%s,%s,%s,%s,%s,(SELECT vacancy_id FROM observations
          WHERE source_id=%s AND external_id=%s ORDER BY source_revision DESC LIMIT 1))
        ON CONFLICT(source_id,external_id,source_revision) DO NOTHING""",
        (
            publication.source_id,
            publication.external_id,
            publication.source_revision,
            event.event_id,
            key,
            Jsonb(publication.model_dump(mode="json")),
            publication.source_id,
            publication.external_id,
        ),
    )


def associate_receipts(conn, publication, vacancy_id):
    conn.execute(
        "UPDATE monitor_publications SET vacancy_id=%s WHERE source_id=%s AND external_id=%s",
        (vacancy_id, publication.source_id, publication.external_id),
    )


def seed_receipts(conn, vacancy_id):
    from types import SimpleNamespace

    rows = conn.execute(
        "SELECT payload,vacancy_id FROM observations WHERE payload_schema_version=2 AND vacancy_id=%s",
        (vacancy_id,),
    ).fetchall()
    import json

    for payload, vacancy_id in rows:
        publication = PublicationV2.model_validate_json(json.dumps(payload))
        capture_receipt(conn, SimpleNamespace(payload=publication, event_id=None))
        associate_receipts(conn, publication, vacancy_id)


BASE = (
    """WITH policy AS (
  SELECT %(active_profiles)s::jsonb AS approved,%(weights)s::jsonb AS weights,
    %(soft)s::numeric AS soft,%(hard)s::numeric AS hard,
    %(partial)s::numeric AS partial
), heads AS (
  SELECT DISTINCT ON(p.source_id,p.external_id) p.*,
    (SELECT min(z.received_at) FROM monitor_publications z
     WHERE z.source_id=p.source_id AND z.external_id=p.external_id) AS first_received_at
  FROM monitor_publications p
  LEFT JOIN opportunity_links ol USING(source_id,external_id)
  LEFT JOIN source_post_heads sp USING(source_id,external_id)
  WHERE (ol.active IS NULL OR ol.active) AND NOT COALESCE(sp.container,false)
    AND NOT COALESCE(ol.discovery_container,false)
  ORDER BY p.source_id,p.external_id,p.source_revision DESC
), entries AS (
  SELECT COALESCE(h.vacancy_id::text,h.pending_key) AS id,h.vacancy_id,
    max(h.received_at) AS received_at, min(h.first_received_at) AS first_received_at,
    array_agg(DISTINCT h.source_id ORDER BY h.source_id) AS sources,
    count(*) AS source_count,
    bool_or(COALESCE(j.state='failed',false) AND o.source_revision IS NULL) AS failed,
    bool_or(o.source_revision IS NULL) AS pending,
    string_agg(h.payload->>'text',E'\\n') AS search_text,
    (array_agg(left(h.payload->>'text',160) ORDER BY h.received_at DESC))[1] AS preview
  FROM heads h LEFT JOIN jobs j ON j.event_id=h.event_id
    LEFT JOIN observations o ON o.source_id=h.source_id AND o.external_id=h.external_id
      AND o.source_revision=h.source_revision
  GROUP BY COALESCE(h.vacancy_id::text,h.pending_key),h.vacancy_id
), cards AS (
  SELECT x.*,e.payload AS evaluation,e.vacancy_version AS version,b.result,
    vp.reason AS processing_reason,
    CASE WHEN vp.state IN ('locally_filtered','screened_out') THEN vp.state
      WHEN x.failed OR EXISTS(SELECT 1 FROM codex_jobs sj
        WHERE sj.vacancy_id=x.vacancy_id AND sj.state='failed') THEN 'failed'
      -- Waiting only while a request can still deliver the description (or, in
      -- legacy content mode, no request exists); otherwise retrieval is final.
      WHEN EXISTS(SELECT 1 FROM codex_jobs sj WHERE sj.vacancy_id=x.vacancy_id
        AND sj.state IN ('waiting_content','content_unavailable')
        AND (EXISTS(SELECT 1 FROM description_requests d WHERE d.target_url=sj.content_url
            AND """
    + live_request_sql("d")
    + """)
          OR (sj.state='waiting_content' AND NOT EXISTS(SELECT 1 FROM description_requests d
            WHERE d.target_url=sj.content_url)))) THEN 'waiting_content'
      WHEN EXISTS(SELECT 1 FROM codex_jobs sj WHERE sj.vacancy_id=x.vacancy_id
        AND sj.state IN ('pending','processing')) THEN 'pending'
      WHEN b.result->>'score' IS NULL AND EXISTS(SELECT 1 FROM codex_jobs sj
        WHERE sj.vacancy_id=x.vacancy_id
        AND sj.state IN ('waiting_content','content_unavailable')) THEN 'content_unavailable'
      WHEN policy.hard IS NOT NULL AND b.result->>'score_state'='insufficient' THEN 'pending'
      WHEN x.pending OR b.result->>'score' IS NULL THEN 'pending' ELSE 'scored' END AS state
  FROM entries x CROSS JOIN policy LEFT JOIN vacancies v ON v.vacancy_id=x.vacancy_id
    LEFT JOIN vacancy_processing vp ON vp.vacancy_id=x.vacancy_id
    LEFT JOIN live_evaluations e ON e.vacancy_id=v.vacancy_id AND e.vacancy_version=v.current_version
    LEFT JOIN LATERAL(SELECT CASE WHEN policy.hard IS NULL THEN value ELSE
      value || jsonb_build_object('evidence_category',value->>'category','category',
        assistant_route_category((value->>'score')::numeric,value->>'eligibility',
          COALESCE(jsonb_array_length(value->'violated'),0),value->>'content_quality',
          value->>'category',policy.soft,policy.hard,policy.partial)) END AS result
      -- An assessment by an older version of an active profile stays visible as
      -- scored (marked stale_version); owner weights scale the stored score.
      FROM (SELECT CASE WHEN policy.weights IS NULL OR raw->>'score' IS NULL
          OR (policy.weights->>(raw->>'profile_id'))::numeric=1 THEN raw
        ELSE raw || jsonb_build_object('raw_score',raw->'score',
          'weight',policy.weights->>(raw->>'profile_id'),
          'score',round((raw->>'score')::numeric*(policy.weights->>(raw->>'profile_id'))::numeric,2)::text) END
        || jsonb_build_object('stale_version',policy.approved IS NOT NULL
          AND policy.approved->(raw->>'profile_id') IS DISTINCT FROM raw->'profile_version') AS value
        FROM jsonb_array_elements(COALESCE(e.payload->'profile_results','[]'::jsonb)) raw
        WHERE (policy.approved IS NULL OR policy.approved ? (raw->>'profile_id'))
          AND (policy.weights IS NULL OR policy.weights ? (raw->>'profile_id'))) weighted
      WHERE (%(profile)s::text IS NULL OR value->>'profile_id'=%(profile)s)
        AND (policy.hard IS NULL OR (value->>'score' IS NOT NULL
          AND COALESCE(value->>'score_state','scored')='scored'))
      ORDER BY CASE WHEN policy.hard IS NULL THEN 0
          WHEN value->>'eligibility'='failed'
            OR COALESCE(jsonb_array_length(value->'violated'),0)>0 THEN 2
          WHEN value->>'content_quality' IN ('post_fallback','fragment') THEN
            CASE WHEN (value->>'score')::numeric>=policy.partial THEN 1 ELSE 2 END
          WHEN (value->>'score')::numeric<policy.soft THEN 2
          WHEN value->>'eligibility'='unknown' THEN 1
          WHEN (value->>'score')::numeric>policy.hard THEN 0 ELSE 1 END,
        (value->>'stale_version')::boolean,
        (value->>'score')::numeric DESC NULLS LAST,value->>'profile_id' LIMIT 1) b ON true
) """
)


def _parameters(
    *,
    limit=50,
    page=0,
    sort="newest",
    q="",
    source=None,
    category=None,
    profile=None,
    min_score=None,
    snapshot=None,
):
    from datetime import UTC, datetime
    from decimal import Decimal, InvalidOperation

    if (
        type(limit) is not int
        or not 1 <= limit <= 100
        or type(page) is not int
        or not 0 <= page <= 100000
    ):
        raise ValueError("invalid feed page")
    if sort not in {"newest", "score"} or category not in {
        None,
        "strong",
        "chosen",
        "potential",
        "rejected",
        "pending",
        "matched",
        "failed",
        "locally_filtered",
        "screened_out",
        "waiting_content",
        "content_unavailable",
    }:
        raise ValueError("invalid feed ordering/category")
    if (
        not isinstance(q, str)
        or len(q) > 500
        or any(
            v is not None and (not isinstance(v, str) or len(v) > 200) for v in (source, profile)
        )
    ):
        raise ValueError("invalid feed filter")
    try:
        minimum = Decimal(str(min_score)) if min_score is not None else None
        if minimum is not None and (not minimum.is_finite() or not 0 <= minimum <= 1):
            raise ValueError("invalid score")
    except InvalidOperation:
        raise ValueError("invalid score") from None
    try:
        ceiling = datetime.fromisoformat(snapshot) if snapshot else datetime.now(UTC)
        if ceiling.tzinfo is None:
            raise ValueError("snapshot needs a timezone")
    except (TypeError, ValueError):
        raise ValueError("invalid snapshot") from None
    return dict(
        limit=limit,
        offset=page * limit,
        sort=sort,
        q=q,
        source=source,
        category=category,
        profile=profile,
        min_score=minimum,
        snapshot=ceiling,
    )


def _card(row):
    ident, received, sources, count, preview, evaluation, version, result, state, total, *rest = row
    processing_reason = rest[0] if rest else None
    evaluation = evaluation or {}
    result = result or {}
    facts = evaluation.get("facts", {})
    display_preview = evaluation.get("preview")
    display = display_preview or {}
    return dict(
        id=ident,
        received_at=received.isoformat(),
        sources=sources,
        source_count=count,
        preview=preview,
        version=version,
        state=state,
        # Why processing stopped (e.g. jev_low_score); shown only for filtered states.
        processing_reason=processing_reason
        if state in {"locally_filtered", "screened_out"}
        else None,
        role=(display.get("role") or {}).get("value") or facts.get("role"),
        company=(display.get("company") or {}).get("value") or facts.get("company"),
        work_arrangements=[option["value"] for option in display.get("work_arrangements", [])],
        display_preview=display_preview,
        score=result.get("score") if state == "scored" else None,
        coverage=result.get("coverage") if state == "scored" else None,
        score_state=result.get("score_state"),
        category=result.get("category") if state == "scored" else None,
        evidence_category=result.get("evidence_category", result.get("category")),
        profile_id=result.get("profile_id"),
        profile_name=result.get("profile_name"),
        stale_profile=bool(result.get("stale_version")) if state == "scored" else False,
        raw_score=result.get("raw_score") if state == "scored" else None,
        weight=result.get("weight") if state == "scored" else None,
        explanation=result.get("explanation"),
        evaluator_version=result.get("evaluator_version"),
        blockers=result.get("violated", []),
        unknown=result.get("unknown", []),
        results=evaluation.get("profile_results", []),
        partial_content=any(
            r.get("content_quality") in {"post_fallback", "fragment"}
            for r in evaluation.get("profile_results", [])
        ),
    ), total


def _policy_parameters(config, conn=None):
    thresholds = getattr(config, "match_thresholds", None)
    weights = None
    if config is not None and conn is not None:
        from .search_settings import profile_weights

        weights = {key: str(value) for key, value in profile_weights(conn, config.profiles).items()}
    return dict(
        active_profiles=Jsonb({p.id: p.version for p in config.profiles if p.enabled})
        if config is not None
        else None,
        weights=Jsonb(weights) if weights is not None else None,
        soft=thresholds.soft if thresholds else None,
        hard=thresholds.hard if thresholds else None,
        partial=thresholds.partial if thresholds else None,
    )


def list_feed(conn, *, config=None, **filters):
    args = _parameters(**filters)
    args.update(_policy_parameters(config, conn))
    where = """WHERE first_received_at<=%(snapshot)s
      AND (%(source)s::text IS NULL OR %(source)s=ANY(sources))
      AND (%(q)s='' OR position(lower(%(q)s) in lower(search_text))>0)
      AND (%(category)s::text IS NULL OR (state='scored' AND result->>'category'=%(category)s) OR state=%(category)s
        OR (%(category)s='matched' AND state='scored' AND result->>'category' IN ('strong','chosen','potential')))
      AND (%(profile)s::text IS NULL OR result IS NOT NULL OR pending)
      AND (%(min_score)s::numeric IS NULL OR (result->>'score')::numeric>=%(min_score)s)"""
    order = (
        "first_received_at DESC,id"
        if args["sort"] == "newest"
        else "(result->>'score')::numeric DESC NULLS LAST,first_received_at DESC,id"
    )
    rows = conn.execute(
        BASE
        + """SELECT id,received_at,sources,source_count,preview,evaluation,version,result,state,
 count(*) OVER(),processing_reason FROM cards """
        + where
        + " ORDER BY "
        + order
        + " LIMIT %(limit)s OFFSET %(offset)s",
        args,
    ).fetchall()
    items = []
    total = 0
    for row in rows:
        card, total = _card(row)
        items.append(card)
    retrievals = retrieval_states(conn, [c["id"] for c in items])
    for card in items:
        card["retrieval"] = retrievals.get(card["id"])
    if not rows and args["offset"]:
        total = conn.execute(BASE + "SELECT count(*) FROM cards " + where, args).fetchone()[0]
    return dict(
        items=items,
        total=total,
        page=args["offset"] // args["limit"],
        limit=args["limit"],
        has_next=args["offset"] + len(items) < total,
        snapshot=args["snapshot"].isoformat(),
    )


def read_item(conn, item_id, publication=0, *, config=None):
    if not isinstance(item_id, str) or not re.fullmatch(
        r"(?:[0-9a-f-]{36}|p_[0-9a-f]{32})", item_id
    ):
        raise ValueError("invalid feed item")
    if type(publication) is not int or not 0 <= publication <= 10000:
        raise ValueError("invalid publication index")
    args = _parameters()
    args.update(_policy_parameters(config, conn))
    args["id"] = item_id
    row = conn.execute(
        BASE
        + """SELECT id,received_at,sources,source_count,preview,evaluation,version,result,state,1,
                            processing_reason FROM cards WHERE id=%(id)s""",
        args,
    ).fetchone()
    if row is None:
        return None
    card, _ = _card(row)
    revisions = conn.execute(
        """SELECT source_id,external_id,source_revision,received_at
      FROM monitor_publications WHERE vacancy_id::text=%s OR pending_key=%s
      ORDER BY received_at DESC,source_id,source_revision DESC LIMIT 100""",
        (item_id, item_id),
    ).fetchall()
    full = conn.execute(
        """SELECT payload FROM monitor_publications WHERE vacancy_id::text=%s OR pending_key=%s
      ORDER BY received_at DESC,source_id,source_revision DESC LIMIT 1 OFFSET %s""",
        (item_id, item_id, publication),
    ).fetchall()
    card.update(
        evaluation=row[5],
        publications=[r[0] for r in full],
        revisions=[
            dict(source_id=s, external_id=e, revision=v, received_at=t.isoformat())
            for s, e, v, t in revisions
        ],
    )
    card["retrieval"] = (
        retrieval_states(conn, [item_id]).get(item_id) if not item_id.startswith("p_") else None
    )
    links = set(card["evaluation"].get("publication_urls", [])) if card["evaluation"] else set()
    for (raw,) in conn.execute(
        "SELECT payload FROM monitor_publications WHERE vacancy_id::text=%s", (item_id,)
    ).fetchall():
        links.update(u for u in [raw.get("publication_url"), raw.get("application_url")] if u)
    if card["evaluation"] and card["evaluation"].get("application_url"):
        links.add(card["evaluation"]["application_url"])
    card["source_links"] = sorted(links)
    return card


_STAGES = {
    "dns": "while resolving the hostname",
    "connect": "while connecting",
    "tls": "during the TLS handshake",
    "headers": "while waiting for response headers",
    "body": "while reading the response body",
    "extraction": "during extraction",
    "discovery": "during link discovery",
}
_TRANSPORT_STAGES = {"dns", "connect", "tls", "headers", "body"}
_LABELS = {
    "missing_description": "No complete job description on the page",
    "unsupported_extraction": "Page layout is not supported by the extractor",
    "ambiguous_job": "Multiple jobs on the page without an exact match",
    "render_required": "Page needs JavaScript rendering",
    "renderer_unavailable": "JavaScript renderer unavailable",
    "access_denied": "Website denied access",
    "login_required": "Website requires sign-in",
    "challenge_required": "Website requires a challenge; it is not bypassed",
    "rate_limited": "Website limited requests",
    "timeout": "Timed out",
    "connection_error": "Connection failed",
    "dns_error": "Hostname lookup failed",
    "tls_error": "TLS handshake failed",
    "partial_response": "Response ended before the page was complete",
    "attempt_limit": "Connection attempt limit reached",
    "blocked_address": "Address blocked by network policy",
    "not_found": "Job page missing or removed",
    "job_archived": "Vacancy archived by the employer",
    "hirify_not_found": "Hirify vacancy archived or removed",
    "response_too_large": "Response exceeded the size limit",
    "retrieval_abandoned": "Retrieval attempts ran out",
}
_FAMILIES = {
    "extraction": {
        "missing_description",
        "unsupported_extraction",
        "ambiguous_job",
        "job_not_found",
        "description_too_large",
        "listing_too_large",
        "unsupported_content_type",
        "unsupported_source",
    },
    "render": {"render_required", "renderer_unavailable"},
    "access": {
        "access_denied",
        "login_required",
        "challenge_required",
        "captcha_required",
        "rate_limited",
        "blocked",
        "forbidden",
    },
    "network": {
        "timeout",
        "connection_error",
        "dns_error",
        "tls_error",
        "partial_response",
        "attempt_limit",
        "http_error",
        "response_too_large",
        "redirect_limit",
        "redirect_cycle",
        "invalid_response",
        "unsupported_encoding",
    },
}


def _family(code):
    if code is None:
        return "other"
    for family, codes in _FAMILIES.items():
        if code in codes:
            return family
    if code.startswith("render"):
        return "render"
    if code.startswith(("access_", "login_", "challenge_", "captcha_")) or code.endswith(
        ("_denied", "_blocked")
    ):
        return "access"
    return "other"


def safe_target(url):
    """Operational target: lowercase host and path only (no credentials/port/query)."""
    from urllib.parse import urlsplit

    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not host:
        return None
    path = "/".join("\u2026" if len(s) > 48 else s for s in parts.path.split("/"))
    value = host.lower() + path
    return value if len(value) <= 200 else value[:199] + "\u2026"


def describe_retrieval(
    *,
    status,
    error_code=None,
    stage=None,
    attempts=None,
    retry_after=None,
    http_status=None,
    active=True,
    discovery=None,
    binding=None,
    ai_scoring=False,
):
    """Classify one current retrieval into a safe cause; never echoes page or message text."""
    code = (
        error_code
        if isinstance(error_code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,99}", error_code)
        else None
    )
    stage = stage if stage in _STAGES else None
    attempts = min(attempts, 64) if type(attempts) is int and attempts >= 0 else None
    family = _family(code)
    discovery = discovery or {}
    stale = bool(
        discovery.get("status") in {"failed", "partial"}
        and status in {"failed", "retrying", "pending"}
        and discovery.get("has_snapshot", True)
    )
    retry = status == "retrying" and retry_after is not None
    if code:
        label = _LABELS.get(code, "Retrieval failed: " + code.replace("_", " "))
        if family == "network" and stage in _TRANSPORT_STAGES:
            label += " " + _STAGES[stage]
        if family == "network" and attempts and attempts > 1:
            label += f" after {attempts} connection attempts"
    links = discovery.get("links") or 0
    if not active:
        cause, phase = "removed", "removed"
        label = "Source binding removed; other current sources may keep this vacancy"
        binding = "removed" if binding is not None else None
    elif status == "pending":
        cause, phase, label = "pending", "retrieval", "Description retrieval queued"
    elif status == "retrying":
        cause, phase = "scheduled_retry", "retrieval"
        label = "Retry scheduled: " + (label if code else "retrieval failed")
    elif status == "failed":
        cause, phase = code or "failed", "retrieval"
        label = label if code else "Retrieval failed"
    elif status in {"discovery", "listing"}:
        phase = "discovery"
        if discovery.get("complete") is False:
            cause = "discovery_partial"
            label = f"Partial link discovery: {links} job link(s); more may exist"
        elif links:
            cause = "discovery" if status == "discovery" else "listing"
            label = f"Links-only post: {links} job link(s) discovered"
        else:
            cause, label = "discovery_empty", "Links-only post: no job links found"
    elif status in {"fetched", "cached"}:
        cause, phase = status, "complete"
        label = "Description retrieved" + (" (cached)" if status == "cached" else "")
    else:
        cause, phase, label = status, "retrieval", str(status).replace("_", " ")
    if stale:
        label += " · previous links kept"
    if binding == "stale":
        label += " · link not confirmed by the latest post observation"
    elif binding == "refreshing":
        label += " · post links are being refreshed"
    if ai_scoring and phase in {"complete", "retrieval"} and status not in {"pending", "retrying"}:
        phase = "ai_scoring"
        label += " · AI scoring in progress"
    return dict(
        cause=cause,
        family=family,
        phase=phase,
        label=label,
        stage=stage,
        code=code,
        attempts=attempts,
        retry_eligible=retry,
        retry_after=retry_after,
        discovery_stale=stale,
        binding=binding,
        ai_scoring=bool(ai_scoring),
    )


def retrieval_states(conn, ids):
    """Latest current retrieval per vacancy; removed bindings sort after current ones."""
    if not ids:
        return {}
    rows = conn.execute(
        """SELECT DISTINCT ON(d.vacancy_id) d.vacancy_id,d.state,d.target_url,
        d.result->>'error_code',d.result->>'message',d.result->'http_status',d.result->>'retry_after',
        d.result->>'diagnostic_stage',d.result->'diagnostic_attempts',
        COALESCE(d.result->>'extraction_version',d.payload->>'extraction_version'),
        d.retrieval_generation,(l.active IS NULL OR l.active),l.kind,
        dh.status,dh.snapshot_id IS NOT NULL,d.result->'discovery'->'complete',
        COALESCE(jsonb_array_length(d.result->'discovery'->'links'),jsonb_array_length(d.result->'links')),
        d.result->'discovery'->>'observed_at',bh.status,bh.snapshot_id=be.snapshot_id,
        EXISTS(SELECT 1 FROM codex_jobs j WHERE j.vacancy_id=d.vacancy_id
          AND j.state IN ('pending','processing'))
        FROM description_requests d JOIN observation_heads h USING(source_id,external_id,source_revision)
        LEFT JOIN opportunity_links l USING(source_id,external_id)
        LEFT JOIN link_discovery_heads dh ON dh.request_id=d.request_id
        LEFT JOIN LATERAL(SELECT e.snapshot_id,s.parent_external_id,s.scope_url
          FROM link_discovery_edges e JOIN link_discovery_snapshots s USING(snapshot_id)
          WHERE l.kind='discovery' AND e.source_id=d.source_id AND e.external_id=d.external_id
          ORDER BY s.generation DESC,s.recorded_at DESC LIMIT 1) be ON true
        LEFT JOIN link_discovery_heads bh ON bh.source_id=d.source_id
          AND bh.parent_external_id=be.parent_external_id AND bh.scope_url=be.scope_url
        WHERE d.vacancy_id::text=ANY(%s) AND d.state<>'superseded'
        ORDER BY d.vacancy_id,(l.active IS NULL OR l.active) DESC,d.updated_at DESC,d.request_id""",
        ([str(x) for x in ids],),
    ).fetchall()
    states = {}
    for row in rows:
        (vacancy, status, url, code, message, http, retry, stage, attempts, version) = row[:10]
        (generation, active, kind, head, has_snapshot, complete, links, observed) = row[10:18]
        binding_head, same_snapshot, scoring = row[18:]
        discovery = (
            dict(
                status=head,
                complete=complete,
                links=links,
                observed_at=observed,
                generation=generation or None,
                has_snapshot=bool(has_snapshot),
            )
            if head is not None or status in {"discovery", "listing"}
            else None
        )
        binding = None
        if kind == "discovery":
            binding = (
                "removed"
                if not active
                else "refreshing"
                if binding_head == "pending"
                else "stale"
                if binding_head == "failed" or not same_snapshot
                else "current"
            )
        view = describe_retrieval(
            status=status,
            error_code=code,
            stage=stage,
            attempts=attempts,
            retry_after=retry,
            http_status=http,
            active=active,
            discovery=discovery,
            binding=binding,
            ai_scoring=scoring,
        )
        view.update(
            status=status,
            target_url=url,
            target=safe_target(url),
            error_code=code,
            message=message,
            http_status=http,
            extractor_version=version,
            generation=generation or None,
            discovery=discovery,
        )
        states[str(vacancy)] = view
    return states
