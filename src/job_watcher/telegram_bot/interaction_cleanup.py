"""Durable, owner-bound retirement of temporary bot dialogs."""

from psycopg.rows import dict_row
from .control import binding_matches

TEMPORARY_ROLES = {
    "anchor",
    "status",
    "feedback",
    "revision",
    "settings",
    "changes",
    "confirmation",
    "feedback_menu",
    "legacy_feedback",
    "source",
    "clarification",
    "cv_questions",
}


def interaction_lock(conn):
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('job_watcher_bot_interactions'))")


def retire_part(conn, part_id, config, now, *, message_id=None):
    interaction_lock(conn)
    if not binding_matches(conn, config):
        raise ValueError("owner_binding_required")
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """SELECT p.*,CASE WHEN s.anchor_part_id=p.part_id THEN s.anchor_message_id END AS physical_anchor_id
        FROM outbound_parts p JOIN preparation_sessions s USING(session_id)
        WHERE p.part_id=%s AND s.owner_id=%s AND p.destination_chat_id=%s AND p.notification_bot_id=%s FOR UPDATE OF p""",
            (part_id, config.owner_id, config.destination_chat_id, config.notification_bot_id),
        )
        part = cursor.fetchone()
    if (
        not part
        or part["purpose"] != "preparation"
        or part["preparation_role"] not in TEMPORARY_ROLES
        or part["operation"] not in {"send", "edit"}
    ):
        raise ValueError("temporary_bot_message_required")
    if part["operation"] == "edit":
        return retire_part(conn, part["target_part_id"], config, now, message_id=message_id)
    if message_id is None and part["physical_anchor_id"]:
        message_id = part["physical_anchor_id"]
    if message_id is not None and (type(message_id) is not int or message_id <= 0):
        raise ValueError("invalid cleanup target")
    existing = conn.execute(
        "SELECT part_id FROM outbound_parts WHERE operation='delete' AND target_part_id=%s",
        (part_id,),
    ).fetchone()
    if existing:
        if message_id:
            conn.execute(
                "UPDATE outbound_parts SET cleanup_message_id=COALESCE(cleanup_message_id,%s) WHERE part_id=%s",
                (message_id, existing[0]),
            )
        return existing[0]
    if part["cleanup_completed_at"]:
        return None
    conn.execute(
        "UPDATE outbound_parts SET cleanup_requested_at=COALESCE(cleanup_requested_at,%s) WHERE part_id=%s",
        (now, part_id),
    )
    conn.execute(
        "UPDATE preparation_prompts SET consumed_at=COALESCE(consumed_at,%s) WHERE part_id=%s",
        (now, part_id),
    )
    # Retired panels must not be resurrected by a queued status edit.
    conn.execute(
        "UPDATE outbound_parts SET state='superseded',last_error_code='dialog_completed' WHERE operation='edit' AND target_part_id=%s AND state IN ('pending','uncertain')",
        (part_id,),
    )
    if part["state"] == "pending" and part["attempt_count"] == 0 and not message_id:
        conn.execute(
            "UPDATE outbound_parts SET state='superseded',cleanup_completed_at=%s,cleanup_outcome='cancelled_unsent' WHERE part_id=%s",
            (now, part_id),
        )
        return None
    if (
        part["state"] in {"failed", "superseded"}
        and not part["telegram_message_id"]
        and not message_id
    ):
        conn.execute(
            "UPDATE outbound_parts SET cleanup_completed_at=%s,cleanup_outcome='unconfirmed' WHERE part_id=%s",
            (now, part_id),
        )
        return None
    from .preparation_repository import queue_text

    cleanup = queue_text(
        conn, config, part["session_id"], "Retire completed dialog", now, role="cleanup"
    )
    conn.execute(
        "UPDATE outbound_parts SET operation='delete',target_part_id=%s,cleanup_message_id=%s WHERE part_id=%s",
        (part_id, message_id, cleanup),
    )
    return cleanup


def retire_group(conn, part_id, config, now, *, message_id=None):
    interaction_lock(conn)
    row = conn.execute(
        "SELECT transient_group_id,session_id FROM outbound_parts WHERE part_id=%s", (part_id,)
    ).fetchone()
    if not row:
        return
    if row[0]:
        parts = conn.execute(
            "SELECT part_id FROM outbound_parts WHERE transient_group_id=%s AND session_id=%s ORDER BY created_at,part_id",
            (row[0], row[1]),
        ).fetchall()
    else:
        parts = [(part_id,)]
    for (ident,) in parts:
        retire_part(conn, ident, config, now, message_id=message_id if ident == part_id else None)


def retire_panel(conn, session_id, config, now, *, job_id=None):
    interaction_lock(conn)
    row = conn.execute(
        """SELECT anchor_part_id FROM preparation_sessions WHERE session_id=%s AND owner_id=%s
    AND destination_chat_id=%s AND notification_bot_id=%s AND (%s::uuid IS NULL OR current_job_id=%s)""",
        (
            session_id,
            config.owner_id,
            config.destination_chat_id,
            config.notification_bot_id,
            job_id,
            job_id,
        ),
    ).fetchone()
    if row and row[0]:
        retire_part(conn, row[0], config, now)


def retire_feedback_parent(conn, prompt_id, config, now):
    """Only close an unused panel that was already present when this prompt opened."""
    interaction_lock(conn)
    row = conn.execute(
        """SELECT a.part_id FROM outbound_parts p JOIN preparation_sessions s USING(session_id)
        JOIN outbound_parts a ON a.part_id=p.reply_part_id AND a.session_id=p.session_id
        WHERE p.part_id=%s AND p.preparation_role='feedback' AND a.preparation_role='anchor'
        AND s.current_job_id IS NULL""",
        (prompt_id,),
    ).fetchone()
    if row:
        retire_part(conn, row[0], config, now)


def reconcile_cleanup(conn, config, now):
    interaction_lock(conn)
    rows = conn.execute(
        """SELECT p.part_id FROM preparation_prompts r JOIN outbound_parts p USING(part_id)
    JOIN preparation_sessions s ON s.session_id=p.session_id WHERE r.consumed_at IS NOT NULL
    AND p.cleanup_requested_at IS NULL AND p.preparation_role IN ('feedback','revision')
    AND s.owner_id=%s AND p.destination_chat_id=%s AND p.notification_bot_id=%s LIMIT 50""",
        (config.owner_id, config.destination_chat_id, config.notification_bot_id),
    ).fetchall()
    for (part,) in rows:
        retire_part(conn, part, config, now)
