"""Matcher-owned durable batching, result cache, fenced leases and final outbox writes."""

from datetime import timedelta
from hashlib import sha256
import json
from uuid import uuid4, UUID

from psycopg.types.json import Jsonb

from job_watcher.contracts.events import EventEnvelopeV4, EventEnvelopeV5
from job_watcher.contracts.semantic import (
    EvaluationV4,
    EvaluationV5,
    EvaluationV6,
    EvaluationV7,
    EvaluationV8,
)
from job_watcher.domain.inference_budget import daily_budget_available
from job_watcher.infrastructure.outbox import enqueue_event
from .semantic import semantic_key, build_prompt
from .screening import ScreeningResult, validate_combined_results
from .repository import current_observations, persist_evaluation, register_profiles


def _not_awaiting_page():
    from .retrieval_recovery import live_request_sql

    return (
        "NOT EXISTS(SELECT 1 FROM codex_job_context pc JOIN description_requests d "
        "ON d.target_url=codex_jobs.content_url WHERE pc.job_id=codex_jobs.job_id "
        "AND pc.content_metadata->>'quality'='post_fallback' AND "
        + live_request_sql(now="%s::timestamptz", recovery=False)
        + ")"
    )


# A job that would assess only the source post waits while its page is being
# (re)requested: the page result re-enqueues the vacancy and Codex runs once.
_NOT_AWAITING_PAGE = _not_awaiting_page()


def _lock(conn):
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('codex-batches'))")


def enqueue_vacancy(
    conn, vacancy_id, profiles, options, now, *, notify=False, refresh_policy=True, content=None
):
    from .content_jobs import enqueue_current_content

    return enqueue_current_content(
        conn,
        vacancy_id,
        profiles,
        options,
        now,
        notify=notify,
        refresh_policy=refresh_policy,
        content=content,
    )


def accept_content(conn, content, profiles, options, now):
    _lock(conn)
    from .application_context import record_source_content

    record_source_content(conn, content)
    updated = conn.execute(
        """INSERT INTO api_vacancy_content VALUES(%s,%s,%s)
        ON CONFLICT(application_url) DO UPDATE SET text_body=EXCLUDED.text_body,fetched_at=EXCLUDED.fetched_at
        WHERE api_vacancy_content.fetched_at<=EXCLUDED.fetched_at RETURNING application_url""",
        (content.application_url, content.text, content.fetched_at),
    ).fetchone()
    if not updated:
        return
    rows = conn.execute(
        "SELECT DISTINCT vacancy_id FROM vacancy_versions WHERE application_url=%s",
        (content.application_url,),
    ).fetchall()
    # First content can precede the first evaluation; observe() already stores identity aliases.
    from job_watcher.domain.identity import normalize_job_url

    rows += conn.execute(
        "SELECT vacancy_id FROM vacancy_identity_aliases WHERE canonical_key=%s",
        (json.dumps(["url", normalize_job_url(content.application_url)], separators=(",", ":")),),
    ).fetchall()
    for (vacancy_id,) in set(rows):
        enqueue_vacancy(conn, vacancy_id, profiles, options, now, notify=content.notify)


def sync_jobs(conn, config, now):
    """Per-claim upkeep plus one bounded page of standing reconciliation.

    Reconciliation (admission, current work, withdrawal of aged vacancies) once
    visited every vacancy on each claim, which outgrew the claim's time under the
    batch lock. It now pages through the reconcile-only recheck, re-armed as soon
    as the previous pass finishes; a pending owner-rule recheck is advanced as is."""
    _lock(conn)
    approved_profiles(config.profiles)
    register_profiles(conn, config.profiles)
    if getattr(config, "content", None) and config.content.enabled:
        from .opportunities import apply_ready_segmentations

        apply_ready_segmentations(conn, config, now)
    row = conn.execute("SELECT pending FROM owner_preference_recheck WHERE singleton").fetchone()
    if row and not row[0]:
        schedule_recheck(conn, refresh_policy=False)
    advance_recheck(conn, config, now)


def schedule_recheck(conn, *, refresh_policy=True):
    """Page every vacancy through enqueue again. refresh_policy=False only reconciles
    work and keeps existing assessments of unchanged content; a pending refreshing
    recheck is never downgraded."""
    conn.execute(
        """UPDATE owner_preference_recheck SET after_id=NULL,
        refresh_policy=CASE WHEN pending THEN refresh_policy OR %s ELSE %s END,pending=true
        WHERE singleton""",
        (refresh_policy, refresh_policy),
    )


RECHECK_PAGE = 100


def advance_recheck(conn, config, now):
    row = conn.execute(
        "SELECT after_id,pending,refresh_policy FROM owner_preference_recheck WHERE singleton FOR UPDATE"
    ).fetchone()
    if not row or not row[1]:
        return
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT vacancy_id FROM vacancies WHERE (%s::uuid IS NULL OR vacancy_id>%s) ORDER BY vacancy_id LIMIT %s",
            (row[0], row[0], RECHECK_PAGE),
        ).fetchall()
    ]
    for vacancy_id in ids:
        from .admission_repository import prepare_publications

        prepare_publications(
            conn,
            vacancy_id,
            current_observations(conn, vacancy_id),
            config.admission,
            config.profiles,
            now,
        )
        enqueue_vacancy(
            conn,
            vacancy_id,
            config.profiles,
            config.codex,
            now,
            refresh_policy=row[2],
            content=getattr(config, "content", None),
        )
    conn.execute(
        "UPDATE owner_preference_recheck SET after_id=%s,pending=%s WHERE singleton",
        (ids[-1] if ids else row[0], len(ids) == RECHECK_PAGE),
    )


def _prompt_items(rows):
    return [
        dict(
            id=str(job_id),
            text=text,
            **({"feedback_rules": feedback} if feedback else {}),
            **({"force_evaluation": True} if forced else {}),
        )
        for job_id, text, _, _, feedback, forced in rows
    ]


def _batch_waits(rows, profiles, options, now):
    if len(rows) >= options.batch_size or any(row[3] or row[5] for row in rows):
        return False
    if rows[0][2] + timedelta(seconds=options.flush_seconds) <= now:
        return False
    # Short batches can already fill the prompt with long descriptions and
    # profile evidence. Waiting for the item limit cannot make this batch fit.
    prompt = build_prompt(
        _prompt_items(rows), profiles, max_characters=options.max_input_characters
    )
    return len(prompt) <= options.max_input_characters


def matcher_ready(conn, config, now):
    """Read-only admission hint for the separate resume worker."""
    options = config.codex
    if not options.enabled:
        return False
    if conn.execute("SELECT 1 FROM owner_preference_recheck WHERE pending").fetchone():
        return True
    from .feedback_learning import learning_ready

    if learning_ready(conn, config, now):
        return True
    if getattr(config, "content", None) and config.content.enabled:
        from .post_segmentation import segmentation_ready

        if segmentation_ready(conn, config, now):
            return True
    if conn.execute(
        "SELECT 1 FROM codex_jobs WHERE state='processing' AND lease_until>%s LIMIT 1", (now,)
    ).fetchone():
        return True
    from .feedback_learning import pending_learning

    if pending_learning(conn):
        return False
    from .jev_shadow import codex_gate, drops_waiting

    if drops_waiting(conn, config):
        return True  # the claim screens them out even during a Codex pause
    gate = conn.execute("SELECT next_attempt_at FROM codex_state WHERE singleton").fetchone()[0]
    if gate and gate > now:
        return False
    gate_sql, gate_params = codex_gate(config, now)
    rows = conn.execute(
        "SELECT job_id,text_body,created_at,attempts,feedback_rules,force_evaluation FROM codex_jobs WHERE (state='pending' AND next_attempt_at<=%s AND coalesce(minimum_input_characters,0)<=%s AND "
        + _NOT_AWAITING_PAGE
        + gate_sql
        + ") OR (state='processing' AND lease_until<=%s AND attempts<%s) ORDER BY created_at LIMIT %s",
        (
            now,
            options.matching_input_limit(1),
            now,
            *gate_params,
            now,
            options.max_attempts,
            options.batch_size,
        ),
    ).fetchall()
    if not rows or _batch_waits(rows, config.profiles, options, now):
        return False
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    used = conn.execute(
        "SELECT count(*),COALESCE(sum(CASE WHEN completed_at IS NULL OR NOT usage_known THEN GREATEST(reserved_tokens,input_tokens+output_tokens) ELSE input_tokens+output_tokens END),0) FROM codex_batches WHERE started_at>=%s AND started_at<%s",
        (day, day + timedelta(days=1)),
    ).fetchone()
    return daily_budget_available(*used, options.daily_batch_limit, options.daily_token_budget, 1)


def claim_batch(conn, config, now):
    from job_watcher.infrastructure.runtime_control import draining

    if draining(conn):
        return None
    options = config.codex
    if not options.enabled:
        return None
    approved_profiles(config.profiles)
    _lock(conn)
    advance_recheck(conn, config, now)
    from .feedback_learning import pending_learning, active_rules

    if pending_learning(conn):
        return None
    from .jev_shadow import apply_filter, codex_gate

    # Applying an existing Jev decision is local work, independent of Codex quota.
    apply_filter(conn, config, now)
    gate = conn.execute("SELECT next_attempt_at FROM codex_state WHERE singleton").fetchone()[0]
    if gate and gate > now:
        return None
    feedback_rules = active_rules(conn, config.profiles)
    exhausted = conn.execute(
        "UPDATE codex_jobs SET state='failed',lease_token=NULL,last_error_code='codex_lease_expired' WHERE state='processing' AND lease_until<=%s AND attempts>=%s RETURNING job_id,attempts",
        (now, options.max_attempts),
    ).fetchall()
    for job_id, attempts in exhausted:
        terminal_failure(conn, job_id, attempts, "codex_lease_expired", now)
    conn.execute(
        "UPDATE codex_jobs SET state='pending',lease_token=NULL,last_error_code='codex_lease_expired' WHERE state='processing' AND lease_until<=%s",
        (now,),
    )
    gate_sql, gate_params = codex_gate(config, now)
    rows = conn.execute(
        """SELECT job_id,vacancy_id,cache_key,text_body,created_at,attempts,feedback_rules,force_evaluation,last_error_code
        FROM codex_jobs WHERE state='pending' AND next_attempt_at<=%s
        AND coalesce(minimum_input_characters,0)<=%s AND """
        + _NOT_AWAITING_PAGE
        + gate_sql
        + """
        ORDER BY created_at,job_id FOR UPDATE SKIP LOCKED""",
        (now, options.matching_input_limit(1), now, *gate_params),
    ).fetchall()
    if not rows:
        return None
    for row in rows:
        if semantic_key(row[3], config.profiles, options, feedback_rules=feedback_rules) != row[2]:
            conn.execute("UPDATE codex_jobs SET state='superseded' WHERE job_id=%s", (row[0],))
    rows = [
        row
        for row in rows
        if semantic_key(row[3], config.profiles, options, feedback_rules=feedback_rules) == row[2]
    ]
    if not rows or _batch_waits(
        [(row[0], row[3], *row[4:8]) for row in rows], config.profiles, options, now
    ):
        return None
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    used = conn.execute(
        "SELECT count(*),COALESCE(sum(CASE WHEN completed_at IS NULL OR NOT usage_known THEN GREATEST(reserved_tokens,input_tokens+output_tokens) ELSE input_tokens+output_tokens END),0) FROM codex_batches WHERE started_at>=%s AND started_at<%s",
        (day, day + timedelta(days=1)),
    ).fetchone()
    if not daily_budget_available(*used, options.daily_batch_limit, options.daily_token_budget, 1):
        conn.execute(
            "UPDATE codex_state SET last_error_code='codex_daily_budget',next_attempt_at=%s WHERE singleton",
            (day + timedelta(days=1),),
        )
        return None
    batch_size = options.batch_size
    rows.sort(key=lambda row: not row[7])  # Keep older jobs first within each priority.
    timeout_retries = [row for row in rows if row[8] == "codex_timeout" and row[5]]
    if timeout_retries:
        timeout_retry = timeout_retries[0]
        # A ready timeout retry leads its smaller batch, even when fresh work
        # sorts earlier. Other error kinds retain their existing retry policy.
        batch_size = max(1, options.batch_size // (2 ** min(timeout_retry[5], 10)))
        rows = timeout_retries + [row for row in rows if not (row[8] == "codex_timeout" and row[5])]
    selected = []
    for row in rows[: 2 * batch_size]:
        if len(selected) == batch_size:
            break
        item = _prompt_items([(row[0], row[3], *row[4:8])])[0]
        candidate = selected + [item]
        limit = options.max_input_characters
        candidate_prompt = build_prompt(candidate, config.profiles, max_characters=limit)
        if len(candidate_prompt) <= limit:
            selected = candidate
            continue
        if selected:
            continue
        singleton_limit = options.matching_input_limit(1)
        if singleton_limit != limit:
            candidate_prompt = build_prompt([item], config.profiles, max_characters=singleton_limit)
        if len(candidate_prompt) <= singleton_limit:
            selected = [item]
            break
        conn.execute(
            "UPDATE codex_jobs SET minimum_input_characters=%s WHERE job_id=%s",
            (len(candidate_prompt), row[0]),
        )
    if not selected:
        return None
    prompt = build_prompt(
        selected, config.profiles, max_characters=options.matching_input_limit(len(selected))
    )
    token = uuid4()
    ids = [UUID(item["id"]) for item in selected]
    conn.execute(
        "UPDATE codex_jobs SET state='processing',attempts=attempts+1,lease_token=%s,lease_until=%s,minimum_input_characters=NULL WHERE job_id=ANY(%s)",
        (token, now + timedelta(seconds=options.lease_seconds), ids),
    )
    reserve = len(prompt.encode()) // 2 + 2000 + len(ids) * 500
    if not daily_budget_available(
        *used, options.daily_batch_limit, options.daily_token_budget, reserve
    ):
        conn.execute(
            "UPDATE codex_jobs SET state='pending',attempts=attempts-1,lease_token=NULL WHERE lease_token=%s",
            (token,),
        )
        conn.execute(
            "UPDATE codex_state SET last_error_code='codex_daily_budget',next_attempt_at=%s WHERE singleton",
            (day + timedelta(days=1),),
        )
        return None
    conn.execute(
        "INSERT INTO codex_batches(token,started_at,item_count,reserved_tokens) VALUES(%s,%s,%s,%s)",
        (token, now, len(ids), reserve),
    )
    from .source_statistics import record_batch_sources

    record_batch_sources(conn, token, selected)
    return dict(
        token=str(token),
        items=selected,
        profiles=[p.model_dump(mode="json") for p in config.profiles if p.enabled],
        options=options.model_dump(mode="json"),
    )


def install_result(conn, vacancy_id, key, results, profiles, now, notify, *, compatible_keys=()):
    from .live_processor import build_live_evaluation
    from job_watcher.contracts.events import EventEnvelopeV6, EventEnvelopeV7, EventEnvelopeV8

    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (str(vacancy_id),))
    version = conn.execute(
        "SELECT current_version FROM vacancies WHERE vacancy_id=%s", (vacancy_id,)
    ).fetchone()[0]
    publications = current_observations(conn, vacancy_id)
    from .admission_repository import admitted_publications

    publications = admitted_publications(conn, publications)
    if not publications:
        return
    context = conn.execute(
        "SELECT c.content_metadata,j.text_body,j.content_url FROM codex_job_context c JOIN codex_jobs j USING(job_id) WHERE j.vacancy_id=%s AND j.cache_key=%s",
        (vacancy_id, key),
    ).fetchone()
    if context and context[0].get("quality", "complete") != "complete":
        results = [
            r.model_copy(
                update={
                    "category": "rejected"
                    if r.eligibility == "failed" or r.violated
                    else "potential",
                    "eligibility": "failed" if r.eligibility == "failed" else "unknown",
                    "unknown": [
                        *r.unknown,
                        "Only incomplete source-post content is available; review the full vacancy.",
                    ],
                    "explanation": (
                        r.explanation + "; Description incomplete; manual review required."
                    )[:600],
                }
            )
            for r in results
        ]
    from .preview import build_preview

    display = (
        conn.execute(
            "SELECT display FROM codex_display WHERE content_sha256=%s",
            (sha256(context[1].encode()).hexdigest(),),
        ).fetchone()
        if context and context[1]
        else None
    )
    preview = (
        build_preview(
            context[1],
            context[0].get("key") or context[2],
            content_origin=context[0].get("origin"),
            display=display[0] if display else None,
        )
        if context and context[1] and not key.startswith("conflict:")
        else None
    )
    preview_signature = preview.model_dump_json() if preview else ""
    metadata = sorted((p.source_id, p.external_id, p.content_hash) for p in publications)
    from .owner_preferences import matching_preference_snapshot

    revisions = matching_preference_snapshot(conn, profiles)
    content_signature = (
        json.dumps(
            {k: context[0].get(k) for k in ("origin", "quality", "content_sha256", "source")},
            sort_keys=True,
        )
        if context and context[0].get("origin") != "hirify_api"
        else ""
    )
    fingerprint = sha256(
        (
            key
            + json.dumps(metadata)
            + (json.dumps(revisions, sort_keys=True) if revisions else "")
            + content_signature
            + preview_signature
        ).encode()
    ).hexdigest()
    previous = conn.execute(
        "SELECT input_fingerprint,COALESCE((payload->>'notify')::boolean,true) FROM live_evaluations WHERE vacancy_id=%s AND vacancy_version=%s",
        (vacancy_id, version),
    ).fetchone()
    compatible_fingerprints = {fingerprint} | {
        sha256(
            (
                old
                + json.dumps(metadata)
                + (json.dumps(revisions, sort_keys=True) if revisions else "")
                + content_signature
                + preview_signature
            ).encode()
        ).hexdigest()
        for old in compatible_keys
    }
    invalidated = conn.execute(
        "SELECT invalidated_through FROM vacancy_processing WHERE vacancy_id=%s", (vacancy_id,)
    ).fetchone()
    if (
        previous
        and previous[0] in compatible_fingerprints
        and (previous[1] or not notify)
        and (not invalidated or invalidated[0] < version)
    ):
        return
    base = build_live_evaluation(
        vacancy_id,
        version + 1,
        publications,
        profiles,
        now=now,
        notify=notify,
    )
    data = base.model_dump(mode="json")
    from .opportunities import preferred_application_url

    if direct_url := preferred_application_url(conn, vacancy_id):
        data["application_url"] = direct_url
    if key.startswith("conflict:"):
        data["application_url"] = None
    data["profile_results"] = [r.model_dump(mode="json") for r in results]
    general = bool(context and context[0].get("origin") in {"telegram_post", "original_page"})
    if general or preview:
        data["content_origin"] = context[0].get("origin", "hirify_api")
        for value in data["profile_results"]:
            value["content_quality"] = context[0].get("quality", "complete")
    if preview:
        data["preview"] = preview.model_dump(mode="json")
    if revisions:
        data["preference_revisions"] = revisions
    shared_policy = any(r.eligibility is not None for r in results)
    evaluation = (
        EvaluationV8
        if preview
        else EvaluationV7
        if general
        else EvaluationV6
        if revisions
        else EvaluationV5
        if shared_policy
        else EvaluationV4
    ).model_validate_json(json.dumps(data))
    persist_evaluation(conn, evaluation)
    from .admission_repository import set_processing_state

    previous = conn.execute(
        "SELECT state FROM vacancy_processing WHERE vacancy_id=%s", (vacancy_id,)
    ).fetchone()
    if previous and previous[0] != "ready":
        set_processing_state(conn, vacancy_id, "ready", "evaluated", now)
    from .application_context import publish_job_context

    publish_job_context(conn, evaluation, key, now)
    conn.execute(
        "INSERT INTO live_evaluations VALUES(%s,%s,%s,%s)",
        (vacancy_id, version + 1, fingerprint, Jsonb(evaluation.model_dump(mode="json"))),
    )
    enqueue_event(
        conn,
        "vacancy.evaluated",
        (
            EventEnvelopeV8
            if preview
            else EventEnvelopeV7
            if general
            else EventEnvelopeV6
            if revisions
            else EventEnvelopeV5
            if shared_policy
            else EventEnvelopeV4
        )(
            event_id=uuid4(),
            schema_version=8
            if preview
            else 7
            if general
            else 6
            if revisions
            else 5
            if shared_policy
            else 4,
            occurred_at=now,
            correlation_id=uuid4(),
            payload=evaluation,
        ),
    )


def complete_batch(conn, config, token, response, usage, now, *, error=None):
    _lock(conn)
    token = UUID(str(token))
    purpose = conn.execute("SELECT purpose FROM codex_batches WHERE token=%s", (token,)).fetchone()
    if purpose and purpose[0] == "feedback":
        from .feedback_learning import complete_interpretation

        return complete_interpretation(conn, config, token, response, usage, now, error=error)
    if purpose and purpose[0] == "post_triage":
        from .post_segmentation import complete_segmentation
        from .opportunities import apply_segmentation

        result = complete_segmentation(conn, config, token, response, usage, now, error=error)
        if (
            result.get("publication")
            and getattr(config, "content", None)
            and config.content.enabled
        ):
            apply_segmentation(conn, config, result["publication"], result["decision"], now)
        return {k: v for k, v in result.items() if k not in {"publication", "decision"}}
    safe_usage = {
        name: max(0, usage.get(name, 0)) if type(usage.get(name, 0)) is int else 0
        for name in ["input_tokens", "cached_input_tokens", "output_tokens"]
    }
    conn.execute(
        "UPDATE codex_batches SET completed_at=%s,input_tokens=%s,cached_input_tokens=%s,output_tokens=%s,error_code=%s,usage_known=%s WHERE token=%s AND completed_at IS NULL",
        (
            now,
            safe_usage["input_tokens"],
            safe_usage["cached_input_tokens"],
            safe_usage["output_tokens"],
            error,
            all(
                type(usage.get(k)) is int and usage[k] >= 0
                for k in ("input_tokens", "output_tokens")
            ),
            token,
        ),
    )
    rows = conn.execute(
        "SELECT job_id,vacancy_id,cache_key,text_body,notify,attempts,feedback_rules,force_evaluation,"
        "last_error_code,last_error_detail FROM codex_jobs "
        "WHERE state='processing' AND lease_token=%s AND lease_until>%s FOR UPDATE",
        (token, now),
    ).fetchall()
    if not rows:
        return dict(completed=0, retried=0)
    items = [
        dict(
            id=str(row[0]),
            text=row[3],
            **({"feedback_rules": row[6]} if row[6] else {}),
            **({"force_evaluation": True} if row[7] else {}),
        )
        for row in rows
    ]
    details, displays = {}, {}
    good, errors = (
        validate_combined_results(response, items, config.profiles, config.codex, details, displays)
        if not error
        else ({}, {item["id"]: error for item in items})
    )
    if errors and not error:
        record_rejected_response(conn, token, response, errors, details, config.profiles, now)
    completed, retried = 0, 0
    affected = set()
    from .feedback_learning import active_rules, pending_learning

    if pending_learning(conn):
        conn.execute(
            "UPDATE codex_jobs SET state='pending',lease_token=NULL,next_attempt_at=%s WHERE lease_token=%s",
            (now + timedelta(seconds=60), token),
        )
        return dict(completed=0, retried=len(rows))
    current_rules = active_rules(conn, config.profiles)
    for job_id, vacancy_id, key, text, notify, attempts, _, _force, last_code, last_detail in rows:
        ident = str(job_id)
        if (
            semantic_key(text, config.profiles, config.codex, feedback_rules=current_rules) != key
            or not conn.execute(
                "SELECT 1 FROM current_content_jobs WHERE job_id=%s", (job_id,)
            ).fetchone()
        ):
            conn.execute(
                "UPDATE codex_jobs SET state='superseded',lease_token=NULL WHERE job_id=%s",
                (job_id,),
            )
            continue
        if ident in good:
            values = good[ident]
            if isinstance(values, ScreeningResult):
                conn.execute(
                    "INSERT INTO codex_screenings VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                    (key, Jsonb(values.model_dump(mode="json")), now),
                )
                conn.execute(
                    "UPDATE codex_jobs SET state='screened_out',lease_token=NULL,last_error_code=NULL,"
                    "last_error_detail=NULL "
                    "WHERE job_id=%s",
                    (job_id,),
                )
                affected.add(vacancy_id)
                completed += 1
                continue
            conn.execute(
                "INSERT INTO codex_cache VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                (key, Jsonb([r.model_dump(mode="json") for r in values]), now),
            )
            conn.execute(
                "INSERT INTO codex_job_results VALUES(%s,%s) ON CONFLICT(job_id) "
                "DO UPDATE SET results=EXCLUDED.results",
                (job_id, Jsonb([r.model_dump(mode="json") for r in values])),
            )
            if ident in displays:
                conn.execute(
                    "INSERT INTO codex_display VALUES(%s,%s,%s) ON CONFLICT(content_sha256) "
                    "DO UPDATE SET display=EXCLUDED.display,recorded_at=EXCLUDED.recorded_at",
                    (sha256(text.encode()).hexdigest(), Jsonb(displays[ident]), now),
                )
            conn.execute(
                "UPDATE codex_jobs SET state='succeeded',lease_token=NULL,last_error_code=NULL,"
                "last_error_detail=NULL WHERE job_id=%s",
                (job_id,),
            )
            completed += 1
            affected.add(vacancy_id)
        else:
            code = errors.get(ident, "codex_invalid_result")
            deferred = code in {"codex_quota", "codex_chatgpt_login_required"}
            # The same structural rejection twice for the same prompt is not retried
            # up to max_attempts: another identical answer would not pass either.
            repeated = (
                code == "codex_invalid_result"
                and details.get(ident) in STRUCTURAL_REJECTIONS
                and last_code == code
                and last_detail == details.get(ident)
            )
            failed = (attempts >= config.codex.max_attempts or repeated) and not deferred
            delay = 3600 if deferred else min(3600, 30 * 2 ** min(attempts - 1, 6))
            conn.execute(
                "UPDATE codex_jobs SET state=%s,lease_token=NULL,next_attempt_at=%s,last_error_code=%s,"
                "last_error_detail=%s,attempts=attempts-%s WHERE job_id=%s",
                (
                    "failed" if failed else "pending",
                    now + timedelta(seconds=delay),
                    code,
                    details.get(ident),
                    int(deferred),
                    job_id,
                ),
            )
            if failed:
                terminal_failure(conn, job_id, attempts, code, now)
            retried += 1
    from .content_jobs import settle_current_content

    for vacancy_id in affected:
        settle_current_content(conn, vacancy_id, config.profiles, now)
    code = error or next(iter(errors.values()), None)
    conn.execute(
        "UPDATE codex_state SET last_error_code=%s,next_attempt_at=%s WHERE singleton",
        (
            code,
            now + timedelta(seconds=3600)
            if code in {"codex_quota", "codex_chatgpt_login_required"}
            else None,
        ),
    )
    return dict(completed=completed, retried=retried)


# Rejections of the answer's shape rather than of an assessment's content: an item or
# profile missing or duplicated, or judgments that do not fit the requested structure.
STRUCTURAL_REJECTIONS = frozenset(
    {
        "missing_or_duplicated_response_item",
        "missing_or_duplicated_semantic_item",
        "missing_or_duplicated_semantic_profile",
        "unused_shared_judgment",
        "unknown_or_duplicate_shared_criterion",
        "duplicate_local_shared_judgment",
        "unsupported_combined_result_kind",
        "incomplete_semantic_criteria",
        "schema_mismatch",
    }
)
REJECTED_RESPONSE_CHARS = 100000
REJECTED_RESPONSE_DAYS = 14
REJECTED_RESPONSE_ROWS = 100


def record_rejected_response(conn, token, response, errors, details, profiles, now):
    """Keep a bounded copy of a rejected raw answer in the matcher schema, never in logs."""
    text = json.dumps(response, ensure_ascii=False, sort_keys=True)
    conn.execute(
        "INSERT INTO codex_rejected_responses VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (
            token,
            now,
            Jsonb({ident: details.get(ident) or code for ident, code in errors.items()}),
            Jsonb({p.id: p.version for p in profiles if p.enabled}),
            text[:REJECTED_RESPONSE_CHARS],
            len(text) > REJECTED_RESPONSE_CHARS,
        ),
    )
    conn.execute(
        """DELETE FROM codex_rejected_responses WHERE recorded_at<%s OR token NOT IN(
        SELECT token FROM codex_rejected_responses ORDER BY recorded_at DESC LIMIT %s)""",
        (now - timedelta(days=REJECTED_RESPONSE_DAYS), REJECTED_RESPONSE_ROWS),
    )


def semantic_status(conn, options, now):
    row = conn.execute(
        "SELECT last_error_code,next_attempt_at FROM codex_state WHERE singleton"
    ).fetchone()
    usage = conn.execute(
        "SELECT count(*),COALESCE(sum(input_tokens),0),COALESCE(sum(cached_input_tokens),0),COALESCE(sum(output_tokens),0) FROM codex_batches WHERE started_at>=%s",
        (now.replace(hour=0, minute=0, second=0, microsecond=0),),
    ).fetchone()
    blocked, largest = conn.execute(
        """SELECT count(*),max(minimum_input_characters) FROM codex_jobs
        WHERE state='pending' AND minimum_input_characters>%s
        AND EXISTS (SELECT 1 FROM current_content_jobs c WHERE c.job_id=codex_jobs.job_id)""",
        (options.matching_input_limit(1),),
    ).fetchone()
    return dict(
        enabled=options.enabled,
        model=options.model,
        batch_size=options.batch_size,
        flush_seconds=options.flush_seconds,
        max_batch_input_characters=options.max_input_characters,
        max_single_input_characters=options.matching_input_limit(1),
        input_budget_blocked=blocked,
        largest_blocked_input_characters=largest,
        states=dict(
            conn.execute("SELECT state,count(*) FROM codex_jobs GROUP BY state").fetchall()
        ),
        cached_results=conn.execute("SELECT count(*) FROM codex_cache").fetchone()[0],
        last_error_code=row[0],
        next_attempt_at=row[1].isoformat() if row[1] else None,
        batches_today=usage[0],
        input_tokens=usage[1],
        cached_input_tokens=usage[2],
        output_tokens=usage[3],
    )


def approved_profiles(profiles):
    active = [p for p in profiles if p.enabled]
    if not active or any(not p.reviewed for p in active):
        raise ValueError("Codex requires approved profiles")


def terminal_failure(conn, job_id, attempts, code, now):
    from job_watcher.contracts.events import EventEnvelope, FailurePayload

    enqueue_event(
        conn,
        "processing.failed",
        EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=now,
            correlation_id=uuid4(),
            payload=FailurePayload(
                service="matcher", failed_event_id=job_id, attempts=attempts, error_code=code
            ),
        ),
    )
