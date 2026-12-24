"""Fenced, budgeted semantic reviews and correction rounds in the writer schema."""

from datetime import timedelta
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from job_watcher.domain.inference_budget import daily_budget_available
from .repository import _budget, _lease
from .review import build_review_prompt, review_fingerprint, validate_review
from .tailoring import build_tailoring_prompt, validate_tailoring


def _draft(conn, claim):
    response, validation, corrections = conn.execute(
        "SELECT inference,validation,correction_count FROM draft_jobs WHERE job_id=%s",
        (claim.request.job_id,),
    ).fetchone()
    if response is None:
        raise ValueError("validation requires a saved draft")
    content = validate_tailoring(response, claim)
    if content.needs_information:
        raise ValueError("validation requires resolved fact conflicts")
    return content.model_dump(mode="json"), validation, corrections


def _cached(claim, response, validation):
    return bool(
        validation and validation.get("input_sha256") == review_fingerprint(claim, response)
    )


def _reserve(conn, claim, kind, prompt, now, *, fingerprint=None):
    reserve = len(prompt.encode()) // 2 + 4096
    _, used = _budget(conn, now)
    if not daily_budget_available(
        *used, claim.options.daily_request_limit, claim.options.daily_token_budget, reserve
    ):
        return dict(token=None, error_code="writer_daily_budget")
    token = uuid4()
    conn.execute(
        "INSERT INTO inference_attempts(token,job_id,started_at,reserved_tokens,kind,input_sha256) VALUES(%s,%s,%s,%s,%s,%s)",
        (token, claim.request.job_id, now, reserve, kind, fingerprint),
    )
    timeout = (
        claim.options.validation_timeout_seconds
        if kind == "review"
        else claim.options.timeout_seconds
    )
    conn.execute(
        "UPDATE draft_jobs SET lease_until=GREATEST(lease_until,%s) WHERE job_id=%s",
        (
            now + timedelta(seconds=timeout + claim.options.compiler_timeout_seconds + 90),
            claim.request.job_id,
        ),
    )
    return dict(token=str(token))


def reserve_validation(conn, claim, now):
    _lease(conn, claim, now)
    response, validation, _ = _draft(conn, claim)
    try:
        prompt = build_review_prompt(claim, response)
        fingerprint = review_fingerprint(claim, response)
    except ValueError:
        return dict(token=None, error_code="writer_input_too_large")
    if validation and validation.get("input_sha256") == fingerprint:
        return dict(token=None, report=validate_review(validation["report"], claim, response))
    return _reserve(
        conn,
        claim,
        "review",
        prompt,
        now,
        fingerprint=fingerprint,
    )


def save_validation(conn, claim, response, usage, now, *, invocation_token):
    _lease(conn, claim, now)
    draft, _, _ = _draft(conn, claim)
    report = validate_review(response, claim, draft)
    token = UUID(str(invocation_token))
    attempt = conn.execute(
        "SELECT kind,input_sha256,response FROM inference_attempts WHERE token=%s AND job_id=%s",
        (token, claim.request.job_id),
    ).fetchone()
    fingerprint = review_fingerprint(claim, draft)
    if not attempt or attempt[:2] != ("review", fingerprint):
        raise ValueError("validation reservation does not match current draft")
    if attempt[2] is not None:
        if attempt[2] != report:
            raise ValueError("validation reservation already completed")
        return
    validation = dict(
        input_sha256=fingerprint,
        model=claim.options.validation_model,
        reasoning=claim.options.validation_reasoning,
        report=report,
    )
    conn.execute(
        "UPDATE draft_jobs SET validation=%s WHERE job_id=%s",
        (Jsonb(validation), claim.request.job_id),
    )
    values = [usage.get(key) for key in ("input_tokens", "output_tokens")]
    values = [value if type(value) is int and value >= 0 else None for value in values]
    conn.execute(
        "UPDATE inference_attempts SET completed_at=%s,input_tokens=%s,output_tokens=%s,response=%s WHERE token=%s",
        (now, *values, Jsonb(report), token),
    )


def reserve_correction(conn, claim, now):
    _lease(conn, claim, now)
    response, validation, corrections = _draft(conn, claim)
    if not _cached(claim, response, validation):
        raise ValueError("correction requires current validation findings")
    report = validate_review(validation["report"], claim, response)
    if not report["findings"]:
        raise ValueError("correction requires current validation findings")
    if corrections >= claim.options.correction_limit:
        return dict(token=None, error_code="writer_validation_failed")
    try:
        prompt = build_tailoring_prompt(
            claim.model_copy(update={"inference": response}),
            review_findings=report["findings"],
        )
    except ValueError:
        return dict(token=None, error_code="writer_input_too_large")
    grant = _reserve(
        conn, claim, "correction", prompt, now, fingerprint=review_fingerprint(claim, response)
    )
    if grant.get("token"):
        conn.execute(
            "UPDATE draft_jobs SET correction_count=correction_count+1 WHERE job_id=%s",
            (claim.request.job_id,),
        )
    return grant


def assert_validated(conn, claim):
    response, validation, _ = _draft(conn, claim)
    if not _cached(claim, response, validation):
        raise ValueError("current draft requires independent validation")
    report = validate_review(validation["report"], claim, response)
    if report["findings"]:
        raise ValueError("current draft has unresolved validation findings")
