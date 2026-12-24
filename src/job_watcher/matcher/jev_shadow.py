"""Jev pre-filter: what Jev decides for each Codex job, and in filter mode its effect.

Each Codex job (its text, profiles and owner rules) gets one row. The host Jev
worker claims rows through ``matcher jev-claim``, asks Jev and returns the raw
answers through ``matcher jev-complete``; the matcher validates them against
questions it builds from its own profiles and stores the derived decisions.

In ``shadow`` mode nothing here affects matching. In ``filter`` mode a fresh
Codex job waits for the strict decision: a drop screens the job out before Codex,
a send, a Jev failure or no decision within ``filter_wait_minutes`` lets Codex
assess it. Forced (owner-requested) and already attempted jobs never wait.
"""

from datetime import timedelta
import json
import re
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from . import jev

_CODE = re.compile(r"^[a-z][a-z0-9_]{0,99}$")
_LIVE_JOB_STATES = ("pending", "processing", "succeeded")
MAX_COMPLETION_CHARACTERS = 2_000_000


def _enqueue(conn, options, now):
    """Add rows for recent Codex jobs that have none yet (re-enqueued jobs count as recent)."""
    since = now - timedelta(hours=options.lookback_hours)
    conn.execute(
        """
        INSERT INTO jev_shadow(job_id,vacancy_id,text_sha256,created_at,next_attempt_at)
        SELECT job_id,vacancy_id,encode(sha256(convert_to(text_body,'UTF8')),'hex'),
               GREATEST(created_at,LEAST(next_attempt_at,%(now)s)),%(now)s
        FROM codex_jobs
        WHERE (created_at>=%(since)s OR (state='pending' AND next_attempt_at>=%(since)s))
          AND state = ANY(%(states)s) AND text_body<>''
        ON CONFLICT DO NOTHING
        """,
        dict(now=now, since=since, states=list(_LIVE_JOB_STATES)),
    )


def filtering(config):
    options = getattr(config, "jev", None)
    return bool(options and options.enabled and options.mode == "filter")


def _awaiting(alias, placeholder):
    """SQL: the Codex job ``alias`` still waits for a Jev decision (filter mode only).

    ``placeholder`` stands for the start of the wait window (now minus the wait).
    """
    return (
        f"({alias}.state='pending' AND {alias}.attempts=0 AND NOT {alias}.force_evaluation "
        f"AND {alias}.next_attempt_at>{placeholder}::timestamptz AND NOT EXISTS("
        f"SELECT 1 FROM jev_shadow js WHERE js.job_id={alias}.job_id AND (js.state='failed' "
        f"OR (js.state='succeeded' AND js.send))))"
    )


def _wait_since(config, now):
    return now - timedelta(minutes=config.jev.filter_wait_minutes)


def codex_gate(config, now):
    """(SQL, params): an extra condition, with one positional placeholder, that a
    ``codex_jobs`` row must meet to be claimed by Codex; empty in shadow mode."""
    if not filtering(config):
        return "", ()
    return " AND NOT " + _awaiting("codex_jobs", "%s"), (_wait_since(config, now),)


_DROPPED = """FROM codex_jobs j JOIN jev_shadow s USING(job_id)
    WHERE s.state='succeeded' AND NOT s.send AND j.state='pending' AND j.attempts=0
      AND NOT j.force_evaluation
      AND EXISTS(SELECT 1 FROM current_content_jobs c WHERE c.job_id=j.job_id)"""


def drops_waiting(conn, config):
    """Pending Codex jobs that a Jev decision drops (e.g. re-enqueued after the drop)."""
    return filtering(config) and bool(conn.execute("SELECT 1 " + _DROPPED + " LIMIT 1").fetchone())


def apply_filter(conn, config, now):
    """Screen out waiting Codex jobs that Jev's strict decision drops; settle their vacancies."""
    if not filtering(config):
        return 0
    rows = conn.execute(
        "UPDATE codex_jobs SET state='screened_out',lease_token=NULL,last_error_code=NULL,"
        "last_error_detail=NULL WHERE job_id IN (SELECT j.job_id "
        + _DROPPED
        + " FOR UPDATE OF j SKIP LOCKED) RETURNING vacancy_id"
    ).fetchall()
    from .content_jobs import settle_current_content

    for vacancy_id in sorted({row[0] for row in rows}):
        settle_current_content(conn, vacancy_id, config.profiles, now)
    return len(rows)


def claim(conn, config, now):
    options = config.jev
    if not options.enabled:
        return None
    _enqueue(conn, options, now)
    conn.execute(
        """UPDATE jev_shadow SET lease_token=NULL,lease_until=NULL,
               last_error_code='jev_lease_expired',
               state=CASE WHEN attempts>=%s THEN 'failed' ELSE 'pending' END
           WHERE state='processing' AND lease_until<=%s""",
        (options.max_attempts, now),
    )
    if drops_waiting(conn, config):
        from .semantic_repository import _lock

        _lock(conn)
        apply_filter(conn, config, now)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    used = conn.execute(
        """SELECT count(*) FROM jev_shadow
           WHERE (state='succeeded' AND completed_at>=%s) OR state='processing'""",
        (day,),
    ).fetchone()[0]
    room = min(options.batch_size, options.daily_vacancy_limit - used)
    if room <= 0:
        return None
    # In filter mode, jobs Codex is waiting for come before shadow-only work.
    order, params = "", dict(now=now, room=room)
    if filtering(config):
        order = _awaiting("j", "%(wait_since)s") + " DESC,"
        params["wait_since"] = _wait_since(config, now)
    rows = conn.execute(
        f"""SELECT s.job_id,j.text_body,j.feedback_rules
           FROM jev_shadow s JOIN codex_jobs j USING(job_id)
           WHERE s.state='pending' AND s.next_attempt_at<=%(now)s
           ORDER BY {order}s.created_at,s.job_id LIMIT %(room)s
           FOR UPDATE OF s SKIP LOCKED""",
        params,
    ).fetchall()
    if not rows:
        return None
    token = uuid4()
    conn.execute(
        """UPDATE jev_shadow SET state='processing',attempts=attempts+1,lease_token=%s,
               lease_until=%s WHERE job_id=ANY(%s)""",
        (token, now + timedelta(seconds=options.lease_seconds), [row[0] for row in rows]),
    )
    return dict(
        token=str(token),
        model=options.model,
        timeout_seconds=options.timeout_seconds,
        profiles=[p.model_dump(mode="json") for p in config.profiles if p.enabled],
        items=[
            dict(id=str(job_id), text=text, feedback_rules=rules or [])
            for job_id, text, rules in rows
        ],
    )


def evaluate(config, feedback_rules, item):
    """Validate one returned item against the matcher's own questions; derive the decision."""
    questions = jev.build_questions(config.profiles, feedback_rules)
    if not isinstance(item, dict):
        raise jev.JevError("jev_invalid_response")
    raw = json.dumps(
        dict(answers=item.get("answers"), usage=item.get("usage"), model=item.get("model"))
    ).encode()
    answers, usage, model = jev.parse_response(raw, questions)
    derived = jev.derive(answers, config.profiles, feedback_rules)
    for result in derived.values():
        score = jev.filter_score(result)
        result["filter_score"] = None if score is None else str(score)
    send, reason = jev.send_to_codex(answers, derived, config.jev.cutoff)
    lenient, lenient_reason = jev.send_to_codex(
        answers, derived, config.jev.cutoff, location_lenient=True
    )
    return dict(
        model=model,
        input_tokens=usage["input_tokens"],
        send=send,
        reason=reason,
        send_lenient=lenient,
        reason_lenient=lenient_reason,
        best_score=jev.best_filter_score(derived),
        results=derived,
        answers=answers,
    )


def _error_code(value, fallback="jev_failed"):
    return value if isinstance(value, str) and _CODE.fullmatch(value) else fallback


def complete(conn, config, payload, now):
    options = config.jev
    if not isinstance(payload, dict):
        raise ValueError("invalid Jev completion")
    token = UUID(str(payload.get("token")))
    items = payload.get("items") if isinstance(payload.get("items"), list) else []
    by_id = {
        item["id"]: item
        for item in items
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    batch_error = payload.get("error")
    rows = conn.execute(
        """SELECT s.job_id,s.attempts,j.feedback_rules
           FROM jev_shadow s JOIN codex_jobs j USING(job_id)
           WHERE s.lease_token=%s AND s.state='processing' FOR UPDATE OF s""",
        (token,),
    ).fetchall()
    completed = failed = 0
    for job_id, attempts, rules in rows:
        item = by_id.get(str(job_id))
        error = None
        if batch_error is not None:
            error = _error_code(batch_error)
        elif item is None:
            error = "jev_missing_result"
        elif item.get("error") is not None:
            error = _error_code(item.get("error"))
        else:
            try:
                decision = evaluate(config, rules or [], item)
            except jev.JevError as failure:
                error = _error_code(failure.code)
        if error:
            terminal = attempts >= options.max_attempts or error == "jev_auth"
            conn.execute(
                """UPDATE jev_shadow SET state=%s,lease_token=NULL,lease_until=NULL,
                       last_error_code=%s,next_attempt_at=%s WHERE job_id=%s""",
                (
                    "failed" if terminal else "pending",
                    error,
                    now + timedelta(seconds=min(3600, 60 * 2 ** max(attempts - 1, 0))),
                    job_id,
                ),
            )
            failed += 1
            continue
        conn.execute(
            """UPDATE jev_shadow SET state='succeeded',lease_token=NULL,lease_until=NULL,
                   last_error_code=NULL,completed_at=%s,model=%s,input_tokens=%s,send=%s,
                   reason=%s,send_lenient=%s,reason_lenient=%s,best_score=%s,results=%s,
                   answers=%s
               WHERE job_id=%s""",
            (
                now,
                decision["model"],
                decision["input_tokens"],
                decision["send"],
                decision["reason"],
                decision["send_lenient"],
                decision["reason_lenient"],
                decision["best_score"],
                Jsonb(decision["results"]),
                Jsonb(decision["answers"]),
                job_id,
            ),
        )
        completed += 1
    result = dict(completed=completed, failed=failed)
    if filtering(config):
        from .semantic_repository import _lock

        _lock(conn)
        result["filtered"] = apply_filter(conn, config, now)
    return result


def status(conn, now, config=None):
    rows = conn.execute(
        """SELECT state,count(*),COALESCE(sum(input_tokens),0) FROM jev_shadow
           WHERE created_at>=%s GROUP BY state""",
        (now - timedelta(days=7),),
    ).fetchall()
    tokens = sum(row[2] for row in rows)
    filtered = conn.execute(
        """SELECT count(*) FROM codex_jobs j JOIN jev_shadow s USING(job_id)
           WHERE j.state='screened_out' AND s.state='succeeded' AND NOT s.send
             AND s.completed_at>=%s""",
        (now - timedelta(days=7),),
    ).fetchone()[0]
    return dict(
        mode=config.jev.mode if config is not None and config.jev.enabled else None,
        filtered_7d=filtered,
        states={row[0]: row[1] for row in rows},
        input_tokens_7d=tokens,
        cost_usd_7d=str(jev.cost_usd(tokens)),
    )
