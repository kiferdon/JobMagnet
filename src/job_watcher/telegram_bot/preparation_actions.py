"""Artifact retrieval and replies bound to explicit revision prompts."""

import json
from uuid import UUID, uuid4
from psycopg.types.json import Jsonb
from job_watcher.contracts.applications import DraftCompleted
from .preparation import vacancy_title
from .preparation_repository import (
    action_button,
    queue_text,
    session_row,
    request_draft,
    panel_retired,
    plan_preparation_update,
    preferred_url,
    session_reply_part,
)


def result_keyboard(conn, config, session, job_id, now):
    target = {"job_id": str(job_id)}
    ident = session["session_id"]
    rows = [
        [
            action_button(
                conn,
                config,
                label,
                name,
                now,
                session_id=ident,
                target={"job_id": str(session["current_job_id"])} if name == "revision" else target,
            )
        ]
        for name, label in [
            ("changes", "View changes"),
            ("revision", "Request revision"),
            ("retrieve", "Retrieve PDF"),
            ("latex", "Download LaTeX"),
            ("applied", "Mark applied"),
        ]
    ]
    applied = conn.execute(
        "SELECT applied FROM manual_applications WHERE owner_id=%s AND vacancy_id=%s",
        (config.owner_id, session["vacancy_id"]),
    ).fetchone()
    if applied and applied[0]:
        rows[-1] = [
            action_button(
                conn, config, "Undo applied", "undo_applied", now, session_id=ident, target=target
            )
        ]
    rows.append(
        [
            action_button(
                conn, config, "Change template or language", "settings", now, session_id=ident
            )
        ]
    )
    if not session["evaluation"].get("unassessed"):
        rows.append(
            [action_button(conn, config, "Match feedback", "feedback", now, session_id=ident)]
        )
    url = preferred_url(conn, session["evaluation"])
    if url:
        rows.append([{"text": "Open vacancy", "url": url}])
        canonical = session["evaluation"].get("application_url")
        if canonical and canonical != url:
            rows.append([{"text": "Hirify page", "url": canonical}])
    head = conn.execute(
        "SELECT vacancy_version FROM evaluation_heads WHERE vacancy_id=%s", (session["vacancy_id"],)
    ).fetchone()
    if head and head[0] > session["vacancy_version"]:
        rows.append(
            [
                action_button(
                    conn,
                    config,
                    f"Use latest vacancy v{head[0]}",
                    "latest",
                    now,
                    session_id=ident,
                    target={"version": head[0]},
                )
            ]
        )
    return {"inline_keyboard": rows}


def result_reply_part(conn, session, config, now):
    """CV files answer the vacancy card with action buttons; a closed card is shown again."""
    if session.get("anchor_part_id") and not panel_retired(conn, session["session_id"]):
        return session["anchor_part_id"]
    return plan_preparation_update(conn, session["session_id"], config, now, force_new=True)


def queue_document(conn, session, config, result, now, *, kind="pdf", automatic=False):
    if automatic:
        old = conn.execute(
            "SELECT part_id FROM outbound_parts WHERE generation_job_id=%s AND automatic_result",
            (result.job_id,),
        ).fetchone()
        if old:
            return old[0]
    artifact = next(item for item in result.artifacts if item.kind == kind)
    language = conn.execute(
        "SELECT request->>'language' FROM preparation_jobs WHERE job_id=%s AND session_id=%s",
        (result.job_id, session["session_id"]),
    ).fetchone()[0]
    body = f"{vacancy_title(session['evaluation'])} / {language} / CV revision {result.revision} — Ready for review"
    markup = result_keyboard(conn, config, session, result.job_id, now)
    part = queue_text(
        conn,
        config,
        session["session_id"],
        body,
        now,
        role="result",
        reply_part_id=result_reply_part(conn, session, config, now),
        markup=markup,
    )
    conn.execute(
        "UPDATE outbound_parts SET operation='document',artifact=%s,generation_job_id=%s,automatic_result=%s WHERE part_id=%s",
        (Jsonb(artifact.model_dump(mode="json")), result.job_id, automatic, part),
    )
    return part


def handle_session_action(conn, name, target, session, config, now):
    job_id = UUID(target["job_id"]) if target.get("job_id") else session["current_job_id"]
    job = conn.execute(
        "SELECT result,state FROM preparation_jobs WHERE job_id=%s AND session_id=%s",
        (job_id, session["session_id"]),
    ).fetchone()
    if name == "answer_questions":
        if job_id != session["current_job_id"]:
            return False
        from .resume_questions import prompt_questions

        return prompt_questions(conn, session, config, now)
    if name in {"retrieve", "latex", "changes"} and (not job or not job[0]):
        return False
    if name == "settings":
        from .preparation_repository import session_keyboard

        queue_text(
            conn,
            config,
            session["session_id"],
            "Choose the template and language for your next explicit revision.",
            now,
            reply_part_id=session["anchor_part_id"],
            role="settings",
            markup={
                "inline_keyboard": session_keyboard(
                    conn, session, config, now, selection_only=True
                )["inline_keyboard"]
                + [
                    [
                        action_button(
                            conn, config, "Cancel", "dismiss", now, session_id=session["session_id"]
                        )
                    ]
                ]
            },
        )
    elif name in {"retrieve", "latex"}:
        result = DraftCompleted.model_validate_json(json.dumps(job[0]))
        queue_document(
            conn, session, config, result, now, kind="latex" if name == "latex" else "pdf"
        )
    elif name == "changes":
        group_id = uuid4()
        result = DraftCompleted.model_validate_json(json.dumps(job[0]))
        body = (
            f"Changes — {vacancy_title(session['evaluation'])}, revision {result.revision}\n"
            + "\n".join("• " + item for item in result.changes)
            + "\nUnsupported requirements:\n"
            + "\n".join("• " + item for item in result.unsupported_requirements)
        )
        from .rendering import split_notification

        for chunk in split_notification(body, config.delivery_limits.max_utf16_units):
            queue_text(
                conn,
                config,
                session["session_id"],
                chunk,
                now,
                role="changes",
                transient_group_id=group_id,
                reply_part_id=session_reply_part(conn, session),
                markup={
                    "inline_keyboard": [
                        [
                            action_button(
                                conn,
                                config,
                                "Done",
                                "dismiss",
                                now,
                                session_id=session["session_id"],
                            )
                        ]
                    ]
                },
            )
        conn.execute(
            "UPDATE preparation_jobs SET reviewed_at=COALESCE(reviewed_at,%s) WHERE job_id=%s",
            (now, job_id),
        )
    elif name in {"revision", "retry", "refresh"}:
        if name == "revision":
            if not job or session["generation_state"] not in {
                "ready",
                "failed",
                "waiting_information",
                "waiting_access",
            }:
                return False
            # A previous PDF's button can recover the current failed revision.
            # Replies remain bound to the current job, never that older result.
            if session["generation_state"] == "failed" and job[0] is not None:
                job_id = session["current_job_id"]
        if session["current_job_id"] != job_id:
            return False
        if name == "revision":
            existing = conn.execute(
                "SELECT r.part_id FROM preparation_prompts r JOIN outbound_parts p USING(part_id) WHERE r.session_id=%s AND r.job_id=%s AND r.kind='revision' AND r.consumed_at IS NULL AND p.cleanup_requested_at IS NULL AND p.state NOT IN ('failed','superseded') LIMIT 1",
                (session["session_id"], job_id),
            ).fetchone()
            if existing:
                return True
            text = (
                "Reply to this message with changes for CV revision "
                + str(session["revision"] + 1)
                + ". New experience must first be confirmed in your private experience inventory."
            )
            if session["generation_state"] != "ready":
                saved = conn.execute(
                    "SELECT request->>'instructions' FROM preparation_jobs WHERE job_id=%s",
                    (job_id,),
                ).fetchone()
                if saved and saved[0]:
                    text += "\nPrevious requested changes:\n" + saved[0][:2000]
                if (session.get("details") or {}).get("error_code") in {
                    "resume_page_limit",
                    "resume_layout_overflow",
                }:
                    text += "\nTo fit the template, say which roles to prioritize and which older or less relevant sections to shorten or omit."
            part = queue_text(
                conn,
                config,
                session["session_id"],
                text,
                now,
                role="revision",
                reply_part_id=session_reply_part(conn, session),
                markup={
                    "inline_keyboard": [
                        [
                            action_button(
                                conn,
                                config,
                                "Cancel",
                                "dismiss",
                                now,
                                session_id=session["session_id"],
                            )
                        ]
                    ],
                    "force_reply": True,
                },
            )
            conn.execute(
                "INSERT INTO preparation_prompts(part_id,session_id,job_id,kind) VALUES(%s,%s,%s,'revision')",
                (part, session["session_id"], job_id),
            )
        else:
            request_draft(
                conn,
                session["session_id"],
                config,
                now,
                new_revision=True,
                refresh_inputs=name == "refresh",
            )
    else:
        from .feedback import handle_feedback_action

        return handle_feedback_action(conn, name, target, session, config, now)
    return True


def handle_prompt_reply(conn, update, config, now):
    from .interaction_cleanup import interaction_lock, retire_part

    interaction_lock(conn)
    from .control import binding_matches

    if (
        update.sender_id != config.owner_user_id
        or update.chat_id != config.destination_chat_id
        or update.chat_type != "private"
        or not binding_matches(conn, config)
    ):
        return False
    row = conn.execute(
        """SELECT r.part_id,r.session_id,r.job_id,r.kind FROM preparation_prompts r JOIN outbound_parts p USING(part_id)
    WHERE p.telegram_message_id=%s AND p.destination_chat_id=%s AND p.notification_bot_id=%s AND r.consumed_at IS NULL FOR UPDATE OF r""",
        (update.reply_to_message_id, update.chat_id, config.notification_bot_id),
    ).fetchone()
    if not row:
        return False
    session = session_row(conn, row[1], config, lock=True)
    if row[3] == "cv_questions":
        from .resume_questions import handle_answer

        return handle_answer(conn, row, session, update, config, now)
    if row[3] == "learning_question":
        from .feedback_learning import handle_learning_reply

        return handle_learning_reply(conn, row, session, update, config, now)
    if row[3] == "free_feedback":
        from .feedback_text import handle_free_feedback_reply

        return handle_free_feedback_reply(conn, row, session, update, config, now)
    if row[3] == "feedback":
        from .feedback import handle_feedback_note

        return handle_feedback_note(conn, row, session, update, config, now)
    if session["current_job_id"] != row[2] or session["generation_state"] not in {
        "ready",
        "failed",
        "waiting_information",
        "waiting_access",
    }:
        return False
    if not update.text or len(update.text) > 4000:
        return False
    accepted = conn.execute(
        "INSERT INTO bot_updates VALUES(%s,'revision',%s) ON CONFLICT DO NOTHING RETURNING update_id",
        (update.update_id, now),
    ).fetchone()
    if not accepted:
        return False
    request_draft(conn, row[1], config, now, instructions=update.text, new_revision=True)
    conn.execute("UPDATE preparation_prompts SET consumed_at=%s WHERE part_id=%s", (now, row[0]))
    retire_part(conn, row[0], config, now)
    return True


def reconcile_application_event(conn, payload, config, now):
    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    from job_watcher.contracts.applications import DraftFailed

    if payload.owner_id != config.owner_id:
        return
    row = conn.execute(
        "SELECT session_id,revision,state_version,result FROM preparation_jobs WHERE job_id=%s FOR UPDATE",
        (payload.job_id,),
    ).fetchone()
    if not row or row[:2] != (payload.session_id, payload.revision):
        return
    is_result = isinstance(payload, DraftCompleted)
    if payload.state_version < row[2] or (
        payload.state_version == row[2] and (not is_result or row[3] is not None)
    ):
        return
    state = (
        "ready" if is_result else "failed" if isinstance(payload, DraftFailed) else payload.state
    )
    result = payload.model_dump(mode="json") if is_result else None
    conn.execute(
        "UPDATE preparation_jobs SET state=%s,state_version=%s,result=COALESCE(%s,result) WHERE job_id=%s",
        (state, payload.state_version, Jsonb(result) if result else None, payload.job_id),
    )
    changed = conn.execute(
        """UPDATE preparation_sessions SET generation_state=%s,state_version=%s,result=COALESCE(%s,result)
    WHERE session_id=%s AND current_job_id=%s RETURNING session_id""",
        (
            state,
            payload.state_version,
            Jsonb(result) if result else None,
            payload.session_id,
            payload.job_id,
        ),
    ).fetchone()
    if changed:
        details = {
            "error_code": getattr(payload, "error_code", None),
            "questions": getattr(payload, "questions", []),
            "wait_until": getattr(payload, "wait_until", None).isoformat()
            if getattr(payload, "wait_until", None)
            else None,
        }
        conn.execute(
            "UPDATE preparation_sessions SET details=%s WHERE session_id=%s",
            (Jsonb(details), payload.session_id),
        )
        plan_preparation_update(conn, payload.session_id, config, now)
    if is_result:
        session = session_row(conn, payload.session_id, config)
        queue_document(conn, session, config, payload, now, automatic=True)
