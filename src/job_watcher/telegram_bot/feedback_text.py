"""Vacancy-level feedback preserves the owner's words and complete profile snapshot."""

import json
from uuid import UUID, uuid4
from psycopg.types.json import Jsonb
from job_watcher.contracts.applications import VacancyFeedback, FeedbackProfile
from job_watcher.contracts.events import EventEnvelopeV2
from job_watcher.infrastructure.outbox import enqueue_event
from .interaction_cleanup import interaction_lock, retire_part
from .preparation_repository import action_button, queue_text, session_reply_part
from .preparation import vacancy_title


def _publish(conn, payload, now):
    enqueue_event(
        conn,
        "vacancy.match-feedback.recorded",
        EventEnvelopeV2(
            event_id=uuid4(),
            schema_version=2,
            occurred_at=now,
            correlation_id=payload.feedback_id,
            payload=payload,
        ),
    )


def save_free_feedback(conn, config, snapshot, text, now):
    from .feedback import _authorized

    interaction_lock(conn)
    _authorized(conn, config)
    stored = conn.execute(
        "SELECT payload FROM evaluations WHERE vacancy_id=%s AND vacancy_version=%s",
        (snapshot["vacancy_id"], snapshot["vacancy_version"]),
    ).fetchone()
    if not stored or stored[0] != snapshot:
        raise ValueError("evaluation_snapshot_mismatch")
    old = conn.execute(
        "SELECT payload FROM vacancy_feedback WHERE owner_id=%s AND vacancy_id=%s AND vacancy_version=%s FOR UPDATE",
        (config.owner_id, snapshot["vacancy_id"], snapshot["vacancy_version"]),
    ).fetchone()
    if old and old[0]["text"] == text and not old[0]["withdrawn"]:
        return VacancyFeedback.model_validate_json(json.dumps(old[0]))
    profiles = [
        FeedbackProfile(profile_id=item["profile_id"], profile_version=item["profile_version"])
        for item in sorted(snapshot["profile_results"], key=lambda p: p["profile_id"])
    ]
    payload = VacancyFeedback(
        feedback_id=UUID(old[0]["feedback_id"]) if old else uuid4(),
        owner_id=config.owner_id,
        vacancy_id=UUID(snapshot["vacancy_id"]),
        vacancy_version=snapshot["vacancy_version"],
        profile_versions=profiles,
        text=text,
        revision=old[0]["revision"] + 1 if old else 1,
        recorded_at=now,
    )
    conn.execute(
        """INSERT INTO vacancy_feedback VALUES(%s,%s,%s,%s,%s,%s)
    ON CONFLICT(owner_id,vacancy_id,vacancy_version) DO UPDATE SET payload=EXCLUDED.payload""",
        (
            payload.feedback_id,
            payload.owner_id,
            payload.vacancy_id,
            payload.vacancy_version,
            Jsonb(payload.model_dump(mode="json")),
            Jsonb(snapshot),
        ),
    )
    _publish(conn, payload, now)
    return payload


def prompt_free_feedback(conn, session, config, now):
    from .feedback import _authorized

    interaction_lock(conn)
    _authorized(conn, config)
    existing = conn.execute(
        """SELECT r.part_id FROM preparation_prompts r JOIN outbound_parts p USING(part_id)
    WHERE r.session_id=%s AND r.kind='free_feedback' AND r.consumed_at IS NULL AND p.cleanup_requested_at IS NULL
    AND p.state NOT IN ('failed','superseded') LIMIT 1""",
        (session["session_id"],),
    ).fetchone()
    if existing:
        return existing[0]
    previous = conn.execute(
        "SELECT payload FROM vacancy_feedback WHERE owner_id=%s AND vacancy_id=%s AND vacancy_version=%s",
        (config.owner_id, session["vacancy_id"], session["vacancy_version"]),
    ).fetchone()
    buttons = [
        [action_button(conn, config, "Cancel", "dismiss", now, session_id=session["session_id"])]
    ]
    if previous and not previous[0]["withdrawn"]:
        buttons.append(
            [
                action_button(
                    conn,
                    config,
                    "Remove previous feedback",
                    "withdraw_feedback",
                    now,
                    session_id=session["session_id"],
                    target={"feedback_id": previous[0]["feedback_id"]},
                )
            ]
        )
    body = (
        "Match feedback — "
        + vacancy_title(session["evaluation"])
        + "\nTell me about this match in your own words. Reply to this message (up to 4000 characters)."
        + " Requirements become hard exclusions by default; say prefer or nice to have for a soft preference. Unclear comments will need clarification."
    )
    if previous:
        body += " Your reply replaces your earlier feedback for this vacancy version."
    part = queue_text(
        conn,
        config,
        session["session_id"],
        body,
        now,
        role="feedback",
        reply_part_id=session_reply_part(conn, session),
        markup={"inline_keyboard": buttons, "force_reply": True},
    )
    conn.execute(
        "INSERT INTO preparation_prompts(part_id,session_id,kind) VALUES(%s,%s,'free_feedback')",
        (part, session["session_id"]),
    )
    return part


def handle_free_feedback_reply(conn, prompt, session, update, config, now):
    if not update.text or not update.text.strip() or len(update.text) > 4000:
        return False
    accepted = conn.execute(
        "INSERT INTO bot_updates VALUES(%s,'feedback-text',%s) ON CONFLICT DO NOTHING RETURNING update_id",
        (update.update_id, now),
    ).fetchone()
    if not accepted:
        return False
    save_free_feedback(conn, config, session["evaluation"], update.text, now)
    conn.execute("UPDATE preparation_prompts SET consumed_at=%s WHERE part_id=%s", (now, prompt[0]))
    retire_part(conn, prompt[0], config, now)
    from .interaction_cleanup import retire_feedback_parent

    retire_feedback_parent(conn, prompt[0], config, now)
    return True


def withdraw_free_feedback(conn, session, config, feedback_id, now):
    from .feedback import _authorized

    interaction_lock(conn)
    _authorized(conn, config)
    old = conn.execute(
        """SELECT payload FROM vacancy_feedback WHERE feedback_id=%s AND owner_id=%s
    AND vacancy_id=%s AND vacancy_version=%s FOR UPDATE""",
        (feedback_id, config.owner_id, session["vacancy_id"], session["vacancy_version"]),
    ).fetchone()
    if not old:
        return False
    payload = VacancyFeedback.model_validate_json(json.dumps(old[0]))
    if not payload.withdrawn:
        payload = payload.model_copy(
            update={"withdrawn": True, "recorded_at": now, "revision": payload.revision + 1}
        )
        conn.execute(
            "UPDATE vacancy_feedback SET payload=%s WHERE feedback_id=%s",
            (Jsonb(payload.model_dump(mode="json")), payload.feedback_id),
        )
        _publish(conn, payload, now)
    return True
