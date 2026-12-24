"""Bind each current source revision to independently eligible description work."""

from hashlib import sha256
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.semantic import SemanticMatchResult


def usable_cached_post_fallback(conn, snapshot):
    """Validate fallback against its own retained source, including container repairs."""
    metadata = snapshot.metadata
    if metadata.get("origin") != "telegram_post" or metadata.get("quality") != "post_fallback":
        return True
    from .repository import parse_observation
    from .content_repository import current_reference
    from job_watcher.contracts.content import PublicationReference
    from .opportunities import post_fallback_quality

    reference = metadata.get("source") or {}
    raw = conn.execute(
        "SELECT o.payload,o.payload_schema_version FROM observation_heads h JOIN observations o "
        "USING(source_id,external_id,source_revision) WHERE h.source_id=%s "
        "AND h.external_id=%s AND h.source_revision=%s AND o.content_hash=%s",
        (
            reference.get("source_id"),
            reference.get("external_id"),
            reference.get("source_revision"),
            reference.get("content_hash"),
        ),
    ).fetchone()
    if not raw:
        return False
    publication = parse_observation(*raw)
    if not current_reference(conn, PublicationReference.of(publication)):
        return False
    parent = conn.execute(
        "SELECT p.container,p.payload->>'text',p.source_revision,p.content_hash,l.external_id "
        "FROM source_post_heads p LEFT JOIN opportunity_links l "
        "ON l.source_id=p.source_id AND l.external_id=p.external_id "
        "WHERE p.source_id=%s AND p.external_id=%s",
        (publication.source_id, publication.external_id),
    ).fetchone()
    if parent:
        if parent[4] is None and parent[2:4] != (
            publication.source_revision,
            publication.content_hash,
        ):
            return False
        if parent[0] and parent[1] == snapshot.text:
            return False
    return snapshot.text == publication.text and bool(post_fallback_quality(conn, publication))


def retained_binding_matches(conn, vacancy_id, url, row, retained_job_id):
    if row is None or retained_job_id is None:
        return False
    retained = conn.execute(
        """SELECT j.job_id,c.content_metadata FROM codex_jobs j JOIN vacancies v USING(vacancy_id)
        JOIN codex_job_context c USING(job_id)
        LEFT JOIN vacancy_processing p USING(vacancy_id)
        WHERE j.job_id=%s AND j.vacancy_id=%s AND j.state='succeeded'
        AND j.text_body=%s AND j.content_url IS NOT DISTINCT FROM %s
        AND (p.invalidated_through IS NULL OR p.invalidated_through<v.current_version)""",
        (retained_job_id, vacancy_id, row.text, url),
    ).fetchone()
    return bool(retained) and all(
        (retained[1] or {}).get(k, default) == row.metadata.get(k, default)
        for k, default in [
            ("origin", "hirify_api"),
            ("quality", "complete"),
            ("content_sha256", None),
            ("source", None),
            ("parent", None),
            ("key", url),
            ("job_url", None),
            ("source_url", None),
        ]
    )


def enqueue_current_content(
    conn, vacancy_id, profiles, options, now, *, notify=False, refresh_policy=True, content=None
):
    if not options.enabled:
        return
    from .semantic_repository import approved_profiles
    from .admission_repository import prepare_publications
    from .repository import current_observations
    from .live_processor import application_link

    approved_profiles(profiles)
    publications = prepare_publications(
        conn, vacancy_id, current_observations(conn, vacancy_id), now=now
    )
    if not publications:
        return
    groups = {}
    for pub in publications:
        link = application_link(pub)
        if content and content.enabled:
            from .opportunities import content_key_for

            link = content_key_for(conn, pub)
        groups.setdefault(link, []).append(pub)
    # Distinct source URLs may describe conflicting versions of the same identity.
    # Keep their work independent, and require full assessment in that context.
    conflicting = len(groups) > 1
    previous_jobs = dict(
        conn.execute(
            "SELECT content_url,job_id FROM current_content_jobs WHERE vacancy_id=%s", (vacancy_id,)
        ).fetchall()
    )
    previous_groups = set(previous_jobs)
    # Retain a baseline only as a whole: a mixed transition must never install
    # an old-profile retained assessment alongside newly assessed contexts.
    retain_baseline = not refresh_policy and previous_groups == {key or "" for key in groups}
    if retain_baseline:
        from .content_repository import load_content

        for url, pubs in groups.items():
            snapshot = load_content(conn, url, allow_general=bool(content and content.enabled))
            if (
                not snapshot
                or not usable_cached_post_fallback(conn, snapshot)
                or not retained_binding_matches(
                    conn, vacancy_id, url, snapshot, previous_jobs.get(url or "")
                )
                or any(
                    conn.execute(
                        "SELECT 1 WHERE EXISTS(SELECT 1 FROM publication_content_bindings "
                        "WHERE source_id=%s AND external_id=%s) AND NOT EXISTS("
                        "SELECT 1 FROM publication_content_bindings WHERE source_id=%s "
                        "AND external_id=%s AND source_revision=%s AND job_id=%s)",
                        (
                            pub.source_id,
                            pub.external_id,
                            pub.source_id,
                            pub.external_id,
                            pub.source_revision,
                            previous_jobs.get(url or ""),
                        ),
                    ).fetchone()
                    for pub in pubs
                )
            ):
                retain_baseline = False
                break
    conn.execute("DELETE FROM current_content_jobs WHERE vacancy_id=%s", (vacancy_id,))
    current = []
    unchanged_baseline = previous_groups == {key or "" for key in groups}
    for url, pubs in sorted(groups.items(), key=lambda pair: pair[0] or ""):
        job_id, retained = enqueue_description(
            conn,
            vacancy_id,
            url,
            profiles,
            options,
            now,
            notify=notify,
            force=conflicting,
            refresh_policy=refresh_policy,
            allow_general=bool(content and content.enabled),
            content_settings=content,
            retained_job_id=previous_jobs.get(url or "") if retain_baseline else None,
        )
        unchanged_baseline = unchanged_baseline and retained
        current.append(job_id)
        conn.execute(
            "INSERT INTO current_content_jobs VALUES(%s,%s,%s)", (vacancy_id, url or "", job_id)
        )
        for pub in pubs:
            conn.execute(
                """INSERT INTO publication_content_bindings VALUES(%s,%s,%s,%s,%s)
                ON CONFLICT(source_id,external_id,source_revision) DO UPDATE SET
                content_url=EXCLUDED.content_url,job_id=EXCLUDED.job_id""",
                (pub.source_id, pub.external_id, pub.source_revision, url, job_id),
            )
    conn.execute(
        "UPDATE codex_jobs SET state='superseded',lease_token=NULL WHERE vacancy_id=%s "
        "AND NOT(job_id=ANY(%s)) AND state IN ('pending','processing','failed','waiting_content',"
        "'content_unavailable','screened_out')",
        (vacancy_id, current),
    )
    if not unchanged_baseline:
        settle_current_content(conn, vacancy_id, profiles, now, notify)


def enqueue_description(
    conn,
    vacancy_id,
    url,
    profiles,
    options,
    now,
    *,
    notify,
    force,
    refresh_policy,
    allow_general=False,
    content_settings=None,
    retained_job_id=None,
):
    from .feedback_learning import active_rules, pending_learning
    from .semantic import semantic_key
    from .application_context import pin_job_context

    from .content_repository import load_content

    row = load_content(conn, url, allow_general=allow_general)
    if row and not usable_cached_post_fallback(conn, row):
        stale, row = row, None
        # One refetch per stale fallback: its failed result re-enqueues this vacancy,
        # and forcing again would loop through the web reader for as long as it fails.
        if (
            content_settings
            and content_settings.enabled
            and not conn.execute(
                "SELECT 1 FROM description_requests WHERE target_url=%s AND requested_at>%s LIMIT 1",
                (url, stale.fetched_at),
            ).fetchone()
        ):
            from .opportunities import ensure_content, content_key_for
            from .repository import current_observations

            ensure_content(
                conn,
                vacancy_id,
                [
                    pub
                    for pub in current_observations(conn, vacancy_id)
                    if content_key_for(conn, pub) == url
                ],
                content_settings,
                now,
                notify=notify,
                force=True,
            )
    if (
        row
        and not refresh_policy
        and retained_binding_matches(conn, vacancy_id, url, row, retained_job_id)
    ):
        return retained_job_id, True
    feedback = active_rules(conn, profiles)
    key = (
        semantic_key(row[0], profiles, options, feedback_rules=feedback)
        if row
        else ("waiting:" + sha256(json.dumps(url).encode()).hexdigest())
    )
    existing = conn.execute(
        "SELECT job_id,state,notify,force_evaluation FROM codex_jobs "
        "WHERE vacancy_id=%s AND cache_key=%s",
        (vacancy_id, key),
    ).fetchone()
    notify = notify or bool(existing and existing[2])
    cached = None
    screening = None
    if row:
        legacy = semantic_key(
            row[0], profiles, options, feedback_rules=feedback, _version="semantic-v2"
        )
        cached = conn.execute(
            "SELECT results FROM codex_cache WHERE cache_key IN (%s,%s) "
            "ORDER BY (cache_key=%s) DESC LIMIT 1",
            (key, legacy, key),
        ).fetchone()
        screening = conn.execute(
            "SELECT 1 FROM codex_screenings WHERE cache_key=%s", (key,)
        ).fetchone()
    force = force or bool(
        existing and existing[3] and existing[1] in {"pending", "processing", "failed"}
    )
    learning = pending_learning(conn)
    in_flight = None  # legacy content mode: content arrives without a request
    if not row and content_settings and content_settings.enabled:
        from .content_repository import retrieval_live

        # Retrieval is final and left no usable text: a terminal state, never an
        # endless wait. A later request (recovery or owner retry) re-enqueues it.
        in_flight = retrieval_live(conn, url, now)
    state = (
        ("waiting_content" if in_flight is not False else "content_unavailable")
        if not row
        else "succeeded"
        if cached and not learning
        else "screened_out"
        if screening and not force and not learning
        else "pending"
    )
    if existing and existing[1] in {"pending", "processing", "failed"} and state == "pending":
        conn.execute(
            "UPDATE codex_jobs SET notify=%s,force_evaluation=%s,content_url=%s,text_body=%s WHERE job_id=%s",
            (notify, force, url, row[0] if row else "", existing[0]),
        )
        if row:
            pin_job_context(conn, vacancy_id, key, row[2].get("key", url), row[0], row[1], row[2])
        return existing[0], False
    job_id = existing[0] if existing else uuid4()
    conn.execute(
        """INSERT INTO codex_jobs(job_id,vacancy_id,cache_key,text_body,state,notify,created_at,
        next_attempt_at,content_url,force_evaluation,cache_hit,feedback_rules,base_cache_key)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(vacancy_id,cache_key) DO UPDATE SET state=EXCLUDED.state,notify=EXCLUDED.notify,
        content_url=EXCLUDED.content_url,force_evaluation=EXCLUDED.force_evaluation,
        text_body=EXCLUDED.text_body,
        cache_hit=EXCLUDED.cache_hit,feedback_rules=EXCLUDED.feedback_rules,
        base_cache_key=EXCLUDED.base_cache_key,lease_token=NULL,
        next_attempt_at=EXCLUDED.next_attempt_at,attempts=0,last_error_code=NULL,
        last_error_detail=NULL""",
        (
            job_id,
            vacancy_id,
            key,
            row[0] if row else "",
            state,
            notify,
            now,
            now,
            url,
            force,
            bool(cached or (screening and not force)),
            Jsonb(feedback),
            semantic_key(row[0], profiles, options) if row else None,
        ),
    )
    if row:
        pin_job_context(conn, vacancy_id, key, row[2].get("key", url), row[0], row[1], row[2])
        conn.execute("UPDATE codex_jobs SET legacy_cache_key=%s WHERE job_id=%s", (legacy, job_id))
    if cached and not learning:
        # Copy a legacy result under its compatible new key, without inference.
        conn.execute(
            "INSERT INTO codex_cache VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
            (key, Jsonb(cached[0]), now),
        )
    return job_id, False


def settle_current_content(conn, vacancy_id, profiles, now, notify=False):
    from .semantic_repository import install_result
    from .admission_repository import set_processing_state

    rows = conn.execute(
        """SELECT DISTINCT j.job_id,j.cache_key,j.state,j.notify,COALESCE(own.results,c.results),
        s.decision,j.text_body,j.legacy_cache_key,js.reason
        FROM current_content_jobs b JOIN codex_jobs j USING(job_id)
        LEFT JOIN codex_job_results own USING(job_id)
        LEFT JOIN codex_cache c USING(cache_key) LEFT JOIN codex_screenings s USING(cache_key)
        LEFT JOIN jev_shadow js ON js.job_id=j.job_id AND js.state='succeeded' AND NOT js.send
        WHERE b.vacancy_id=%s ORDER BY j.cache_key""",
        (vacancy_id,),
    ).fetchall()
    if not rows:
        return
    full = [r for r in rows if r[2] == "succeeded" and r[4] is not None]
    notify = notify or any(r[3] for r in rows)
    if len(rows) == 1 and full:
        r = full[0]
        values = [SemanticMatchResult.model_validate(x) for x in r[4]]
        install_result(
            conn,
            vacancy_id,
            r[1],
            values,
            profiles,
            now,
            notify,
            compatible_keys=[r[7]] if r[7] else [],
        )
    elif all(r[2] == "screened_out" for r in rows):
        # Codex screening first; otherwise the Jev pre-filter dropped the text.
        reasons = [r[5]["reason"] if r[5] else "jev_" + (r[8] or "filtered") for r in rows]
        set_processing_state(conn, vacancy_id, "screened_out", reasons[0], now)
    elif full:
        # Never silently choose one conflicting source as authoritative. Preserve
        # a plausible opportunity for review, without fabricating a CV context.
        values = []
        for profile in profiles:
            if not profile.enabled:
                continue
            candidates = [
                SemanticMatchResult.model_validate(x)
                for r in full
                for x in r[4]
                if x["profile_id"] == profile.id
            ]
            # Ineligible results keep their fit score, so eligibility ranks first.
            best = max(
                candidates,
                key=lambda value: (
                    value.eligibility != "failed" and not value.violated,
                    value.score,
                ),
            )
            failed = best.eligibility == "failed" or bool(best.violated)
            values.append(
                best.model_copy(
                    update={
                        "category": "rejected" if failed else "potential",
                        "eligibility": "failed" if best.eligibility == "failed" else "unknown",
                        "unknown": best.unknown
                        + [
                            "Current source descriptions differ or await content; review each source."
                        ],
                        "explanation": (best.explanation + "; Source descriptions require review.")[
                            :600
                        ],
                    }
                )
            )
        fingerprint = sha256(json.dumps([(r[1], r[2]) for r in rows]).encode()).hexdigest()
        install_result(conn, vacancy_id, "conflict:" + fingerprint, values, profiles, now, notify)
    else:
        set_processing_state(conn, vacancy_id, "pending", "content_pending", now)
