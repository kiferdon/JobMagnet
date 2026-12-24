"""Clarification replies belong to the exact feedback revision that needs them."""

from psycopg.types.json import Jsonb
from .interaction_cleanup import interaction_lock, retire_part
from .control import binding_matches


def accept_learning_result(conn, result, config, now):
    interaction_lock(conn)
    if result.owner_id != config.owner_id or not binding_matches(conn, config):
        return False
    current = conn.execute(
        "SELECT payload FROM vacancy_feedback WHERE feedback_id=%s AND owner_id=%s",
        (result.feedback_id, config.owner_id),
    ).fetchone()
    if not current or current[0]["revision"] != result.revision or current[0]["withdrawn"]:
        return False
    saved = conn.execute(
        """INSERT INTO feedback_interpretations VALUES(%s,%s,%s) ON CONFLICT(feedback_id)
        DO UPDATE SET revision=EXCLUDED.revision,payload=EXCLUDED.payload WHERE feedback_interpretations.revision<EXCLUDED.revision RETURNING feedback_id""",
        (result.feedback_id, result.revision, Jsonb(result.model_dump(mode="json"))),
    ).fetchone()
    if not saved:
        return False
    if result.status not in {"clarification", "needs_capacity"}:
        return True
    from .preparation_repository import session_row, queue_text, action_button, session_reply_part

    row = conn.execute(
        """SELECT session_id FROM preparation_sessions WHERE owner_id=%s AND vacancy_id=%s AND vacancy_version=%s
        AND destination_chat_id=%s AND notification_bot_id=%s ORDER BY created_at DESC LIMIT 1""",
        (
            config.owner_id,
            current[0]["vacancy_id"],
            current[0]["vacancy_version"],
            config.destination_chat_id,
            config.notification_bot_id,
        ),
    ).fetchone()
    if not row:
        return True
    session = session_row(conn, row[0], config)
    if result.status == "needs_capacity":
        queue_text(
            conn,
            config,
            row[0],
            result.message
            or "Your feedback needs more matching capacity before a rule can be applied.",
            now,
            role="confirmation",
            reply_part_id=session_reply_part(conn, session),
            markup={
                "inline_keyboard": [
                    [
                        action_button(
                            conn, config, "Edit feedback", "feedback", now, session_id=row[0]
                        )
                    ],
                    [action_button(conn, config, "Done", "dismiss", now, session_id=row[0])],
                ]
            },
        )
        return True
    prompt = queue_text(
        conn,
        config,
        row[0],
        "Please clarify your match feedback:\n"
        + result.question
        + "\nReply to this message. No exclusion has been added yet.",
        now,
        role="clarification",
        reply_part_id=session_reply_part(conn, session),
        markup={
            "force_reply": True,
            "inline_keyboard": [
                [action_button(conn, config, "Cancel", "dismiss", now, session_id=row[0])]
            ],
        },
    )
    conn.execute(
        "INSERT INTO preparation_prompts(part_id,session_id,kind) VALUES(%s,%s,'learning_question')",
        (prompt, row[0]),
    )
    conn.execute(
        "INSERT INTO feedback_learning_prompts VALUES(%s,%s,%s)",
        (prompt, result.feedback_id, result.revision),
    )
    return True


def handle_learning_reply(conn, prompt, session, update, config, now):
    if not update.text or not update.text.strip() or len(update.text) > 4000:
        return False
    row = conn.execute(
        """SELECT q.feedback_id,q.revision,f.payload FROM feedback_learning_prompts q
        JOIN vacancy_feedback f USING(feedback_id) WHERE q.part_id=%s AND f.owner_id=%s""",
        (prompt[0], config.owner_id),
    ).fetchone()
    if not row or row[1] != row[2]["revision"] or row[2]["withdrawn"]:
        return False
    if not conn.execute(
        "INSERT INTO bot_updates VALUES(%s,'feedback-clarification',%s) ON CONFLICT DO NOTHING RETURNING update_id",
        (update.update_id, now),
    ).fetchone():
        return False
    from .feedback_text import save_free_feedback

    save_free_feedback(conn, config, session["evaluation"], update.text, now)
    conn.execute("UPDATE preparation_prompts SET consumed_at=%s WHERE part_id=%s", (now, prompt[0]))
    retire_part(conn, prompt[0], config, now)
    return True
