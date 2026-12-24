"""Explicit feedback and manual applied assertions; no matching-policy writes."""

import json
from uuid import UUID, uuid4
from psycopg.types.json import Jsonb
from job_watcher.contracts.applications import MatchFeedback
from job_watcher.contracts.events import EventEnvelope
from job_watcher.infrastructure.outbox import enqueue_event
from .control import binding_matches
from .preparation_repository import plan_preparation_update

REASONS = {
    "specialization": "Wrong specialization",
    "location": "Wrong location",
    "seniority": "Wrong seniority",
    "evidence": "Incorrect evidence",
    "other": "Other reason",
}


def _authorized(conn, config):
    if not binding_matches(conn, config):
        raise ValueError("owner_binding_required")


def record_match_feedback(conn, config, snapshot, profile, reason, note, now):
    _authorized(conn, config)
    if reason not in REASONS:
        raise ValueError("invalid_feedback_reason")
    if not any(
        (r["profile_id"], r["profile_version"])
        == (profile["profile_id"], profile["profile_version"])
        for r in snapshot["profile_results"]
    ):
        raise ValueError("profile_snapshot_mismatch")
    stored = conn.execute(
        "SELECT payload FROM evaluations WHERE vacancy_id=%s AND vacancy_version=%s",
        (snapshot["vacancy_id"], snapshot["vacancy_version"]),
    ).fetchone()
    if not stored or stored[0] != snapshot:
        raise ValueError("evaluation_snapshot_mismatch")
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('owner-feedback'))")
    row = conn.execute(
        "SELECT feedback_id,payload FROM match_feedback WHERE owner_id=%s AND vacancy_id=%s AND vacancy_version=%s AND profile_id=%s AND profile_version=%s",
        (
            config.owner_id,
            snapshot["vacancy_id"],
            snapshot["vacancy_version"],
            profile["profile_id"],
            profile["profile_version"],
        ),
    ).fetchone()
    ident = row[0] if row else uuid4()
    if row and (row[1]["reason"], row[1]["note"], row[1].get("withdrawn", False)) == (
        reason,
        note,
        False,
    ):
        return ident
    payload = MatchFeedback(
        feedback_id=ident,
        owner_id=config.owner_id,
        vacancy_id=UUID(str(snapshot["vacancy_id"])),
        vacancy_version=snapshot["vacancy_version"],
        profile_id=profile["profile_id"],
        profile_version=profile["profile_version"],
        reason=reason,
        note=note,
        recorded_at=now,
    )
    conn.execute(
        """INSERT INTO match_feedback VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(feedback_id) DO UPDATE SET payload=EXCLUDED.payload""",
        (
            ident,
            config.owner_id,
            payload.vacancy_id,
            payload.vacancy_version,
            payload.profile_id,
            payload.profile_version,
            Jsonb(payload.model_dump(mode="json")),
            Jsonb(snapshot),
        ),
    )
    _publish(conn, payload, now)
    return ident


def _publish(conn, payload, now):
    enqueue_event(
        conn,
        "vacancy.match-feedback.recorded",
        EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=now,
            correlation_id=payload.feedback_id,
            payload=payload,
        ),
    )


def export_feedback(conn, owner_id):
    legacy = [
        row[0]
        for row in conn.execute(
            "SELECT payload FROM match_feedback WHERE owner_id=%s ORDER BY vacancy_id,vacancy_version,profile_id,profile_version",
            (owner_id,),
        ).fetchall()
    ]
    current = [
        row[0]
        for row in conn.execute(
            "SELECT payload FROM vacancy_feedback WHERE owner_id=%s ORDER BY vacancy_id,vacancy_version",
            (owner_id,),
        ).fetchall()
    ]
    return legacy + current


def prompt_free_feedback(conn, session, config, now):
    from .feedback_text import prompt_free_feedback as prompt

    return prompt(conn, session, config, now)


def set_applied(conn, config, vacancy_id, job_id, applied, now):
    _authorized(conn, config)
    if type(applied) is not bool:
        raise ValueError("applied_assertion_required")
    if not conn.execute("SELECT 1 FROM evaluations WHERE vacancy_id=%s", (vacancy_id,)).fetchone():
        raise ValueError("vacancy_not_found")
    if (
        job_id
        and not conn.execute(
            "SELECT 1 FROM preparation_jobs j JOIN preparation_sessions s USING(session_id) WHERE j.job_id=%s AND s.owner_id=%s AND s.vacancy_id=%s",
            (job_id, config.owner_id, vacancy_id),
        ).fetchone()
    ):
        raise ValueError("resume_revision_not_found")
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('owner-applications'))")
    old = conn.execute(
        "SELECT applied,job_id FROM manual_applications WHERE owner_id=%s AND vacancy_id=%s",
        (config.owner_id, vacancy_id),
    ).fetchone()
    if old and old == (applied, job_id):
        return
    conn.execute(
        """INSERT INTO manual_applications VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(owner_id,vacancy_id) DO UPDATE SET job_id=EXCLUDED.job_id,applied=EXCLUDED.applied,applied_at=EXCLUDED.applied_at,updated_at=EXCLUDED.updated_at""",
        (config.owner_id, vacancy_id, job_id, applied, now if applied else None, now),
    )
    conn.execute(
        "INSERT INTO application_assertions VALUES(%s,%s,%s,%s,%s,%s)",
        (uuid4(), config.owner_id, vacancy_id, job_id, applied, now),
    )


def feedback_menu(conn, session, config, now):
    return prompt_free_feedback(conn, session, config, now)


def handle_feedback_action(conn, name, target, session, config, now):
    _authorized(conn, config)
    if name in {"applied", "undo_applied"}:
        job_id = UUID(target["job_id"]) if target.get("job_id") else session["current_job_id"]
        set_applied(conn, config, session["vacancy_id"], job_id, name == "applied", now)
        plan_preparation_update(conn, session["session_id"], config, now)
    elif name in {"feedback", "feedback_reason", "feedback_note"}:
        prompt_free_feedback(conn, session, config, now)
    elif name == "withdraw_feedback":
        from .feedback_text import withdraw_free_feedback

        return withdraw_free_feedback(conn, session, config, target["feedback_id"], now)
    elif name == "feedback_undo":
        row = conn.execute(
            "SELECT payload FROM match_feedback WHERE feedback_id=%s AND owner_id=%s AND vacancy_id=%s AND vacancy_version=%s",
            (
                target["feedback_id"],
                config.owner_id,
                session["vacancy_id"],
                session["vacancy_version"],
            ),
        ).fetchone()
        if not row:
            return False
        payload = MatchFeedback.model_validate_json(json.dumps(row[0])).model_copy(
            update={"withdrawn": True, "recorded_at": now}
        )
        if not row[0].get("withdrawn"):
            conn.execute(
                "UPDATE match_feedback SET payload=%s WHERE feedback_id=%s",
                (Jsonb(payload.model_dump(mode="json")), payload.feedback_id),
            )
            _publish(conn, payload, now)

    else:
        return False
    return True


def handle_feedback_note(conn, prompt, session, update, config, now):
    if not update.text or len(update.text) > 2000:
        return False
    feedback_id = conn.execute(
        "SELECT feedback_id FROM preparation_prompts WHERE part_id=%s", (prompt[0],)
    ).fetchone()[0]
    row = conn.execute(
        "SELECT payload FROM match_feedback WHERE feedback_id=%s AND owner_id=%s",
        (feedback_id, config.owner_id),
    ).fetchone()
    if not row:
        return False
    accepted = conn.execute(
        "INSERT INTO bot_updates VALUES(%s,'feedback-note',%s) ON CONFLICT DO NOTHING RETURNING update_id",
        (update.update_id, now),
    ).fetchone()
    if not accepted:
        return False
    record_match_feedback(
        conn, config, session["evaluation"], row[0], row[0]["reason"], update.text, now
    )
    conn.execute("UPDATE preparation_prompts SET consumed_at=%s WHERE part_id=%s", (now, prompt[0]))
    from .interaction_cleanup import retire_part

    retire_part(conn, prompt[0], config, now)
    return True
