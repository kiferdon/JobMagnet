"""Fenced generation claims, pinned private snapshots and independent admission."""

from datetime import UTC, datetime, timedelta
import json
from typing import Any
from uuid import UUID, uuid4

from pydantic import Field
from psycopg.types.json import Jsonb

from job_watcher.config_writer import WriterSettings
from job_watcher.contracts.applications import (
    DraftRequest,
    DraftRequestV2,
    DraftRequestV3,
    DraftRequestV4,
    parse_draft_request,
    DraftProgress,
    DraftProgressV2,
    DraftCompleted,
    DraftFailed,
)
from job_watcher.contracts.base import WireModel
from job_watcher.contracts.events import EventEnvelope, EventEnvelopeV2, FailurePayload
from job_watcher.domain.inference_budget import daily_budget_available
from job_watcher.infrastructure.jobs import LeaseLost, assert_lease
from job_watcher.infrastructure.outbox import enqueue_event
from .experience import ExperienceSnapshot, load_experience
from .templates import TemplateSnapshot


class GenerationClaim(WireModel):
    request: DraftRequestV4 | DraftRequestV3 | DraftRequestV2 | DraftRequest
    token: UUID
    lease_until: datetime
    experience: ExperienceSnapshot = Field(repr=False)
    template: TemplateSnapshot = Field(repr=False)
    text: str = Field(repr=False)
    options: WriterSettings
    inference: dict[str, Any] | None = Field(default=None, repr=False)
    previous_inference: dict[str, Any] | None = Field(default=None, repr=False)
    preferences: dict = Field(default_factory=dict, repr=False)


def _identity(request):
    return dict(
        owner_id=request.owner_id,
        session_id=request.session_id,
        job_id=request.job_id,
        revision=request.revision,
    )


def _progress(conn, request, phase, now, error=None):
    row = conn.execute(
        "SELECT state_version,phase,error_code FROM draft_jobs WHERE job_id=%s FOR UPDATE",
        (request.job_id,),
    ).fetchone()
    if row[1:] == (phase, error):
        return row[0]
    version = row[0] + 1
    conn.execute(
        "UPDATE draft_jobs SET state_version=%s,phase=%s,error_code=%s WHERE job_id=%s",
        (version, phase, error, request.job_id),
    )
    questions = []
    if error == "writer_needs_information":
        saved = conn.execute(
            "SELECT inference FROM draft_jobs WHERE job_id=%s", (request.job_id,)
        ).fetchone()[0]
        questions = [
            item[:400]
            for item in (saved or {}).get("needs_information", [])[:20]
            if isinstance(item, str)
        ]
    wait = (
        conn.execute(
            "SELECT next_attempt_at FROM draft_jobs WHERE job_id=%s", (request.job_id,)
        ).fetchone()[0]
        if error == "writer_daily_budget"
        else None
    )
    progress = DraftProgressV2 if wait else DraftProgress
    event = progress(
        **_identity(request),
        state_version=version,
        state=phase,
        error_code=error,
        questions=questions,
        **({"wait_until": wait} if wait else {}),
    )
    enqueue_event(
        conn,
        "application.draft.progress",
        (EventEnvelopeV2 if wait else EventEnvelope)(
            event_id=uuid4(),
            schema_version=2 if wait else 1,
            occurred_at=now,
            correlation_id=request.job_id,
            payload=event,
        ),
    )
    return version


def _waiting(conn, request, state, error, now, *, until=None):
    conn.execute(
        "UPDATE draft_jobs SET state=%s,next_attempt_at=%s WHERE job_id=%s",
        (state, until or now, request.job_id),
    )
    _progress(
        conn,
        request,
        "waiting_access" if state == "waiting_access" else "waiting_information",
        now,
        error,
    )


def _template(options, request):
    from .templates import read_snapshot, snapshot_path

    if options.template_directory.is_symlink():
        raise ValueError("private template unavailable")
    path = snapshot_path(
        options.template_directory,
        request.template_id,
        request.template_version,
        request.language,
    )
    template = read_snapshot(path)
    if (
        template.metadata.template_id,
        template.metadata.version,
        template.metadata.language,
        template.metadata.owner_id,
    ) != (request.template_id, request.template_version, request.language, request.owner_id):
        raise ValueError("template selection mismatch")
    return template


def _budget(conn, now):
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    used = conn.execute(
        """SELECT count(*),COALESCE(sum(CASE WHEN input_tokens IS NULL OR output_tokens IS NULL
        THEN reserved_tokens ELSE input_tokens+output_tokens END),0) FROM inference_attempts
        WHERE started_at>=%s AND started_at<%s AND (error_code IS NULL OR error_code NOT IN
        ('codex_chatgpt_login_required','codex_unavailable'))""",
        (day, day + timedelta(days=1)),
    ).fetchone()
    return day, used


def _reservation(request, experience, template, text, options, inference=None, preferences=None):
    from types import SimpleNamespace
    from .tailoring import build_tailoring_prompt

    value = SimpleNamespace(
        request=request,
        experience=experience,
        template=template,
        text=text,
        options=options,
        inference=inference,
        preferences=preferences or {},
    )
    return len(build_tailoring_prompt(value).encode()) // 2 + 4096


PRIVATE_OPTIONS = {
    "experience_file",
    "template_directory",
    "artifact_directory",
    "service_token_file",
}
DYNAMIC_OPTIONS = {"daily_request_limit", "daily_token_budget", "max_attempts"}


def pinned_options(snapshot, current):
    values = current.model_dump(mode="json")
    values.update((snapshot or {}).get("generation_options", {}))
    return WriterSettings.model_validate_json(json.dumps(values))


def claim_generation(conn, settings, now):
    from job_watcher.infrastructure.runtime_control import draining

    if draining(conn):
        return None
    options = getattr(settings.config, "writer", WriterSettings())
    if not options.enabled:
        return None
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('application-writer-claim'))")
    conn.execute(
        """UPDATE draft_jobs SET state='queued',lease_token=NULL,lease_until=NULL
        WHERE state='processing' AND lease_until<=%s""",
        (now,),
    )
    if conn.execute("SELECT 1 FROM draft_jobs WHERE state='processing' LIMIT 1").fetchone():
        return None
    rows = conn.execute(
        """SELECT request,input_snapshot,inference,attempt_count FROM draft_jobs
        WHERE state IN ('queued','waiting_content','waiting_information','waiting_access')
        AND next_attempt_at<=%s AND owner_id=%s ORDER BY created_at,job_id FOR UPDATE SKIP LOCKED LIMIT 20""",
        (now, settings.config.owner_id),
    ).fetchall()
    current_options = options
    for raw, snapshot, inference, attempts in rows:
        options = pinned_options(snapshot, current_options)
        request = parse_draft_request(raw)
        if attempts >= options.max_attempts:
            _fail(conn, request, "writer_attempts_exhausted", now)
            continue
        context = conn.execute(
            "SELECT payload FROM application_contexts WHERE vacancy_id=%s AND vacancy_version=%s",
            (request.context.vacancy_id, request.context.vacancy_version),
        ).fetchone()
        content = conn.execute(
            "SELECT text_body FROM source_contents WHERE canonical_url=%s AND content_sha256=%s",
            (request.context.content.canonical_url, request.context.content.sha256),
        ).fetchone()
        if not context or not content:
            _waiting(conn, request, "waiting_content", "vacancy_content_pending", now)
            continue
        if context[0] != request.context.model_dump(mode="json"):
            _fail(conn, request, "application_context_mismatch", now)
            continue
        if isinstance(request, DraftRequestV4):
            if conn.execute(
                "SELECT 1 FROM vacancy_processing_fences WHERE vacancy_id=%s AND invalidated_through>=%s",
                (request.context.vacancy_id, request.context.vacancy_version),
            ).fetchone():
                _fail(conn, request, "application_context_stale", now)
                continue
            if conn.execute(
                "SELECT 1 FROM application_contexts WHERE vacancy_id=%s AND vacancy_version>%s LIMIT 1",
                (request.context.vacancy_id, request.context.vacancy_version),
            ).fetchone():
                _fail(conn, request, "application_context_stale", now)
                continue
            from .content import general_content_error

            error = general_content_error(conn, request.context.content, content[0])
            if error == "vacancy_content_pending":
                _waiting(conn, request, "waiting_content", error, now)
                continue
            if error:
                _fail(conn, request, error, now)
                continue
        try:
            if snapshot:
                experience = ExperienceSnapshot.model_validate_json(
                    json.dumps(snapshot["experience"])
                )
                template = TemplateSnapshot.model_validate_json(json.dumps(snapshot["template"]))
            else:
                parent = (
                    conn.execute(
                        "SELECT input_snapshot FROM draft_jobs WHERE job_id=%s",
                        (request.parent_job_id,),
                    ).fetchone()
                    if request.parent_job_id
                    else None
                )
                if parent and parent[0] and not request.refresh_inputs:
                    experience = ExperienceSnapshot.model_validate_json(
                        json.dumps(parent[0]["experience"])
                    )
                    previous_template = TemplateSnapshot.model_validate_json(
                        json.dumps(parent[0]["template"])
                    )
                    previous_selection = (
                        previous_template.metadata.template_id,
                        previous_template.metadata.version,
                        previous_template.metadata.language,
                    )
                    template = (
                        previous_template
                        if previous_selection
                        == (request.template_id, request.template_version, request.language)
                        else _template(options, request)
                    )
                else:
                    experience = load_experience(options.experience_file)
                    experience = experience.model_copy(update={"facts": experience.confirmed_facts})
                    template = _template(options, request)
                from .answers import incorporate_answers, incorporate_instructions

                experience = incorporate_answers(experience, template, request)
                experience = incorporate_instructions(experience, template, request)
                if not experience.facts:
                    raise ValueError("no confirmed facts")
                from .preferences import cv_preference_snapshot

                preferences = (
                    parent[0].get("preferences", {})
                    if parent
                    and parent[0]
                    and not request.refresh_inputs
                    and not getattr(request, "refresh_preferences", False)
                    else cv_preference_snapshot(
                        conn, request.owner_id, template.metadata.template_id, request.session_id
                    )
                )
                snapshot = dict(
                    preferences=preferences,
                    experience=experience.model_dump(mode="json"),
                    template=template.model_dump(mode="json"),
                    generation_options=options.model_dump(
                        mode="json", exclude=PRIVATE_OPTIONS | DYNAMIC_OPTIONS
                    ),
                )
        except (OSError, ValueError):
            _waiting(conn, request, "waiting_information", "resume_inputs_need_review", now)
            continue
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        previous_inference = (
            conn.execute(
                "SELECT inference FROM draft_jobs WHERE job_id=%s", (request.parent_job_id,)
            ).fetchone()[0]
            if request.parent_job_id
            else None
        )
        try:
            reserve = _reservation(
                request,
                experience,
                template,
                content[0],
                options,
                inference or previous_inference,
                snapshot.get("preferences", {}),
            )
        except ValueError:
            _waiting(conn, request, "waiting_information", "writer_input_too_large", now)
            continue
        if not inference:
            day, used = _budget(conn, now)
            if not daily_budget_available(
                *used, options.daily_request_limit, options.daily_token_budget, reserve
            ):
                _waiting(
                    conn,
                    request,
                    "waiting_access",
                    "writer_daily_budget",
                    now,
                    until=day + timedelta(days=1),
                )
                continue
        token = uuid4()
        until = now + timedelta(seconds=options.lease_seconds)
        conn.execute(
            """UPDATE draft_jobs SET state='processing',lease_token=%s,lease_until=%s,
            input_snapshot=%s,attempt_count=attempt_count+1 WHERE job_id=%s""",
            (token, until, Jsonb(snapshot), request.job_id),
        )
        if not inference:
            conn.execute(
                "INSERT INTO inference_attempts(token,job_id,started_at,reserved_tokens) VALUES(%s,%s,%s,%s)",
                (token, request.job_id, now, reserve),
            )
        _progress(conn, request, "compiling" if inference else "tailoring", now)
        return GenerationClaim(
            request=request,
            token=token,
            lease_until=until,
            experience=experience,
            template=template,
            text=content[0],
            options=options,
            inference=inference,
            previous_inference=previous_inference,
            preferences=snapshot.get("preferences", {}),
        )
    return None


def _lease(conn, claim, now):
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('application-writer-claim'))")
    row = conn.execute(
        "SELECT lease_token,lease_until,state FROM draft_jobs WHERE job_id=%s FOR UPDATE",
        (claim.request.job_id,),
    ).fetchone()
    if not row or row[2] != "processing":
        raise LeaseLost("writer claim lost")
    assert_lease(row[0], row[1], claim.token, now)


def renew_generation(conn, claim, now):
    _lease(conn, claim, now)
    conn.execute(
        "UPDATE draft_jobs SET lease_until=%s WHERE job_id=%s",
        (now + timedelta(seconds=claim.options.lease_seconds), claim.request.job_id),
    )


def save_inference(conn, claim, response, usage, now, *, invocation_token=None):
    _lease(conn, claim, now)
    if not isinstance(response, dict) or len(json.dumps(response).encode()) > 200000:
        raise ValueError("invalid writer inference")
    token = UUID(str(invocation_token)) if invocation_token else claim.token
    previous = conn.execute(
        "SELECT response,kind,input_sha256 FROM inference_attempts WHERE token=%s AND job_id=%s",
        (token, claim.request.job_id),
    ).fetchone()
    if not previous:
        raise ValueError("inference reservation missing")
    if previous[1] == "review":
        raise ValueError("review must use validation settlement")
    if previous[0] is not None:
        if previous[0] != response:
            raise ValueError("inference reservation already completed")
        return
    if previous[1] == "correction":
        from .review import review_fingerprint

        current, count = conn.execute(
            "SELECT inference,correction_count FROM draft_jobs WHERE job_id=%s",
            (claim.request.job_id,),
        ).fetchone()
        if count > claim.options.correction_limit or previous[2] != review_fingerprint(
            claim, current
        ):
            raise ValueError("correction reservation no longer matches draft")
    conn.execute(
        "UPDATE draft_jobs SET inference=%s,validation=NULL WHERE job_id=%s",
        (Jsonb(response), claim.request.job_id),
    )
    values = [usage.get(key) for key in ("input_tokens", "output_tokens")]
    values = [v if type(v) is int and v >= 0 else None for v in values]
    conn.execute(
        "UPDATE inference_attempts SET completed_at=%s,input_tokens=%s,output_tokens=%s,response=%s WHERE token=%s",
        (now, *values, Jsonb(response), token),
    )
    _progress(conn, claim.request, "compiling", now)


def _fail(conn, request, code, now):
    version = _progress(conn, request, "failed", now, code)
    conn.execute(
        "UPDATE draft_jobs SET state='failed',lease_token=NULL,lease_until=NULL WHERE job_id=%s",
        (request.job_id,),
    )
    enqueue_event(
        conn,
        "application.draft.failed",
        EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=now,
            correlation_id=request.job_id,
            payload=DraftFailed(**_identity(request), state_version=version, error_code=code),
        ),
    )
    attempts = conn.execute(
        "SELECT attempt_count FROM draft_jobs WHERE job_id=%s", (request.job_id,)
    ).fetchone()[0]
    enqueue_event(
        conn,
        "processing.failed",
        EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=now,
            correlation_id=request.job_id,
            payload=FailurePayload(
                service="application_writer",
                failed_event_id=request.job_id,
                attempts=attempts,
                error_code=code,
            ),
        ),
    )


def defer_generation(conn, claim, code, now, *, terminal=False, usage=None, invocation_token=None):
    _lease(conn, claim, now)
    token = UUID(str(invocation_token)) if invocation_token else claim.token
    if code in {"codex_quota", "codex_chatgpt_login_required", "codex_unavailable"}:
        pending = conn.execute(
            "SELECT kind FROM inference_attempts WHERE token=%s AND job_id=%s AND response IS NULL AND completed_at IS NULL",
            (token, claim.request.job_id),
        ).fetchone()
        if pending and pending[0] == "correction":
            conn.execute(
                "UPDATE draft_jobs SET correction_count=GREATEST(0,correction_count-1) WHERE job_id=%s",
                (claim.request.job_id,),
            )
    # Error text never reaches events. Reject anything except a bounded code.
    import re

    if not re.fullmatch(r"[a-z0-9_]{1,80}", code):
        code = "writer_failed"
    deferred = code in {"codex_quota", "codex_chatgpt_login_required", "writer_daily_budget"}
    attempts = conn.execute(
        "SELECT attempt_count FROM draft_jobs WHERE job_id=%s", (claim.request.job_id,)
    ).fetchone()[0]
    waiting_information = code in {
        "resume_template_needs_baseline",
        "writer_needs_information",
        "writer_input_too_large",
    }
    if waiting_information:
        _waiting(
            conn,
            claim.request,
            "waiting_information",
            code,
            now,
            until=datetime.max.replace(tzinfo=UTC),
        )
        conn.execute(
            "UPDATE draft_jobs SET lease_token=NULL,lease_until=NULL WHERE job_id=%s",
            (claim.request.job_id,),
        )
    elif terminal or (attempts >= claim.options.max_attempts and not deferred):
        _fail(conn, claim.request, code, now)
    else:
        conn.execute(
            """UPDATE draft_jobs SET state=%s,lease_token=NULL,lease_until=NULL,
            next_attempt_at=%s,attempt_count=attempt_count-%s WHERE job_id=%s""",
            (
                "waiting_access" if deferred else "queued",
                now
                + timedelta(
                    seconds=3600 if deferred else min(3600, 30 * 2 ** min(attempts - 1, 6))
                ),
                int(deferred),
                claim.request.job_id,
            ),
        )
        _progress(conn, claim.request, "waiting_access" if deferred else "queued", now, code)
    conn.execute(
        "UPDATE inference_attempts SET completed_at=%s,error_code=%s WHERE token=%s AND response IS NULL",
        (now, code, token),
    )
    if code in {"codex_chatgpt_login_required", "codex_unavailable"}:
        conn.execute(
            "UPDATE inference_attempts SET input_tokens=0,output_tokens=0 WHERE token=%s AND response IS NULL",
            (token,),
        )
    elif usage and all(
        type(usage.get(key)) is int and usage[key] >= 0 for key in ("input_tokens", "output_tokens")
    ):
        conn.execute(
            "UPDATE inference_attempts SET input_tokens=%s,output_tokens=%s WHERE token=%s AND response IS NULL",
            (usage["input_tokens"], usage["output_tokens"], token),
        )


def reserve_repair(conn, claim, now):
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('application-writer-claim'))")
    _lease(conn, claim, now)
    row = conn.execute(
        "SELECT repair_count,inference FROM draft_jobs WHERE job_id=%s", (claim.request.job_id,)
    ).fetchone()
    if row[0] >= claim.options.repair_limit or row[1] is None:
        return dict(token=None, error_code="writer_repair_exhausted")
    reserve = _reservation(
        claim.request,
        claim.experience,
        claim.template,
        claim.text,
        claim.options,
        row[1],
        claim.preferences,
    )
    day, used = _budget(conn, now)
    if not daily_budget_available(
        *used, claim.options.daily_request_limit, claim.options.daily_token_budget, reserve
    ):
        return dict(token=None, error_code="writer_daily_budget")
    token = uuid4()
    conn.execute(
        "UPDATE draft_jobs SET repair_count=repair_count+1 WHERE job_id=%s", (claim.request.job_id,)
    )
    conn.execute(
        "INSERT INTO inference_attempts(token,job_id,started_at,reserved_tokens,kind) VALUES(%s,%s,%s,%s,'layout')",
        (token, claim.request.job_id, now, reserve),
    )
    conn.execute(
        "UPDATE draft_jobs SET lease_until=GREATEST(lease_until,%s) WHERE job_id=%s",
        (
            now
            + timedelta(
                seconds=claim.options.timeout_seconds + claim.options.compiler_timeout_seconds + 90
            ),
            claim.request.job_id,
        ),
    )
    return dict(token=str(token))


def complete_generation(conn, claim, result, now):
    from .artifacts import ArtifactStore
    from .validation_repository import assert_validated

    _lease(conn, claim, now)
    assert_validated(conn, claim)
    completed = (
        DraftCompleted.model_validate_json(json.dumps(result))
        if isinstance(result, dict)
        else result
    )
    if _identity(completed) != _identity(claim.request):
        raise ValueError("writer result identity mismatch")
    store = ArtifactStore(claim.options.artifact_directory, claim.options.artifact_max_bytes)
    for item in completed.artifacts:
        if store.metadata(completed.owner_id, completed.job_id, item.artifact_id) != item:
            raise ValueError("writer result artifact mismatch")
    version = _progress(conn, claim.request, "ready", now)
    completed = completed.model_copy(update={"state_version": version})
    conn.execute(
        "UPDATE draft_jobs SET state='ready',result=%s,lease_token=NULL,lease_until=NULL WHERE job_id=%s",
        (Jsonb(completed.model_dump(mode="json")), claim.request.job_id),
    )
    enqueue_event(
        conn,
        "application.draft.completed",
        EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=now,
            correlation_id=claim.request.job_id,
            payload=completed,
        ),
    )


def writer_status(conn, options, now):
    usage = conn.execute(
        """SELECT count(*),COALESCE(sum(input_tokens),0),COALESCE(sum(output_tokens),0)
        FROM inference_attempts WHERE started_at>=%s""",
        (now.replace(hour=0, minute=0, second=0, microsecond=0),),
    ).fetchone()
    _, budget_usage = _budget(conn, now)
    artifact_files = [
        path
        for path in options.artifact_directory.glob("*/content")
        if path.is_file() and not path.is_symlink()
    ]
    return dict(
        retained_artifacts=len(artifact_files),
        retained_bytes=sum(path.stat().st_size for path in artifact_files),
        enabled=options.enabled,
        states=dict(
            conn.execute("SELECT state,count(*) FROM draft_jobs GROUP BY state").fetchall()
        ),
        requests_today=budget_usage[0],
        reserved_or_used_tokens=budget_usage[1],
        input_tokens=usage[1],
        output_tokens=usage[2],
    )
