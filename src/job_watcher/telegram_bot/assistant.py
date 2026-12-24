"""Fast owner-only intake; external inference runs in the host assistant worker."""

from uuid import uuid4
from datetime import timedelta
from psycopg.types.json import Jsonb

from .control import binding_matches
from .assistant_repository import queue_task_reply


def accept_assistant_callback(conn, update, config, now):
    if (
        not config.assistant.enabled
        or not update.callback_data
        or not update.callback_data.startswith("c:")
    ):
        return False
    if not binding_matches(conn, config):
        return False
    row = conn.execute(
        "SELECT action,target FROM assistant_tokens WHERE token=%s AND owner_id=%s AND chat_id=%s AND bot_id=%s",
        (update.callback_data[2:], config.owner_id, update.chat_id, config.notification_bot_id),
    ).fetchone()
    if not row:
        return False
    action, target = row
    if action == "source_review":
        from .assistant_sources import accept_source_review

        return accept_source_review(conn, update, config, target, update.callback_data[2:], now)
    if action != "undo":
        from .assistant_proposals import handle_proposal_callback

        return handle_proposal_callback(conn, update, config, action, target, now)
    from job_watcher.contracts.assistant import AssistantPlan, PreferenceAction, AnswerAction
    from uuid import UUID

    old = conn.execute(
        "SELECT payload,state,desired_active FROM assistant_preferences WHERE action_id=%s AND owner_id=%s",
        (UUID(target["action_id"]), config.owner_id),
    ).fetchone()
    if old and old[1] == "applied" and old[2]:
        undo = PreferenceAction.model_validate_json(
            __import__("json").dumps(
                {
                    **old[0],
                    "key": "undo",
                    "operation": "remove",
                    "supersedes": [target["action_id"]],
                }
            )
        )
    else:
        undo = AnswerAction(
            kind="answer",
            key="notice",
            text="This preference was already changed or removed. Newer preferences were preserved.",
            evidence_refs=[],
        )
    return queue_direct_plan(
        conn,
        update,
        config,
        AssistantPlan(actions=[undo], question=None),
        "Undo preference " + target["action_id"],
        now,
    )


def queue_direct_plan(conn, update, config, plan, text, now):
    accepted = conn.execute(
        "INSERT INTO bot_updates VALUES(%s,'assistant-action',%s) ON CONFLICT DO NOTHING RETURNING update_id",
        (update.update_id, now),
    ).fetchone()
    if not accepted:
        return False
    ident = uuid4()
    conn.execute(
        "INSERT INTO assistant_receipts VALUES(%s,%s,%s,%s,%s,%s)",
        (
            update.update_id,
            config.owner_id,
            update.message_id,
            update.reply_to_message_id,
            text,
            now,
        ),
    )
    conn.execute(
        "INSERT INTO assistant_tasks(task_id,update_id,owner_id,next_attempt_at,settings,plan,created_at,updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            ident,
            update.update_id,
            config.owner_id,
            now,
            Jsonb(config.assistant.model_dump(mode="json")),
            Jsonb(plan.model_dump(mode="json")),
            now,
            now,
        ),
    )
    for action in plan.actions:
        conn.execute(
            "INSERT INTO assistant_actions(task_id,action_key,kind) VALUES(%s,%s,%s)",
            (ident, action.key, action.kind),
        )
    queue_task_reply(conn, config, ident, "ack", "Received. I’ll apply this action once.", now)
    return True


def accept_assistant_message(conn, update, config, now):
    if (
        not config.assistant.enabled
        or update.callback_data
        or (not update.text and not update.media_kind)
        or (update.text is not None and not update.text.strip() and not update.media_kind)
    ):
        return False
    if (update.sender_id, update.chat_id, update.chat_type) != (
        config.owner_user_id,
        config.destination_chat_id,
        "private",
    ) or not binding_matches(conn, config):
        return False
    if (
        update.media_kind
        or not update.text
        or not update.text.strip()
        or len(update.text) > config.assistant.max_message_characters
        or (
            update.text.split()[0].split("@")[0].casefold() == "/do"
            and len(update.text.split(maxsplit=1)) == 1
        )
    ):
        from job_watcher.contracts.assistant import AssistantPlan, AnswerAction

        message = (
            "This assistant currently accepts text only. The attachment and caption were not used for changes; send the requested action as text."
            if update.media_kind
            else "Send a nonempty text request within the configured message limit."
        )
        return queue_direct_plan(
            conn,
            update,
            config,
            AssistantPlan(actions=[AnswerAction(kind="answer", key="unsupported", text=message)]),
            (
                f"[Unsupported media: {update.media_kind}; caption omitted]"
                if update.media_kind
                else update.text or "[unsupported empty message]"
            )[: config.assistant.max_message_characters],
            now,
        )
    text = (
        (
            update.text.split(maxsplit=1)[1].strip()
            if len(update.text.split(maxsplit=1)) == 2
            else ""
        )
        if update.text.split()[0].split("@")[0].lower() == "/do"
        else update.text
    )
    if not text or len(text) > config.assistant.max_message_characters:
        text = "[Unsupported empty or oversized message; explain the configured text limit without taking any action.]"
    parent = (
        conn.execute(
            "SELECT assistant_task_id FROM outbound_parts WHERE telegram_message_id=%s AND destination_chat_id=%s AND notification_bot_id=%s AND assistant_task_id IS NOT NULL",
            (update.reply_to_message_id, config.destination_chat_id, config.notification_bot_id),
        ).fetchone()
        if update.reply_to_message_id
        else None
    )
    if parent is None:
        parent = conn.execute(
            """SELECT task_id FROM assistant_tasks WHERE owner_id=%s AND state='needs_clarification'
            AND updated_at>=%s AND task_id=(SELECT task_id FROM assistant_tasks WHERE owner_id=%s ORDER BY update_id DESC LIMIT 1)""",
            (config.owner_id, now - timedelta(minutes=30), config.owner_id),
        ).fetchone()
    if is_short_confirmation(text):
        allowed = (
            parent
            and conn.execute(
                """SELECT 1 FROM assistant_tasks t WHERE t.task_id=%s AND t.owner_id=%s
            AND t.state='needs_clarification' AND t.question IS NOT NULL
            AND NOT EXISTS(SELECT 1 FROM assistant_tasks c WHERE c.parent_task_id=t.task_id AND c.state NOT IN ('failed','cancelled') AND (c.state IN ('queued','waiting_access','interpreting','preparing') OR EXISTS(SELECT 1 FROM assistant_actions a WHERE a.task_id=c.task_id AND a.kind NOT IN ('answer','runtime_status','query_matches','record_task_brief','read_data','show_results'))))
            AND EXISTS(SELECT 1 FROM outbound_parts p WHERE p.assistant_task_id=t.task_id AND p.assistant_role LIKE 'result:%%' AND p.state='sent')
            AND NOT EXISTS(SELECT 1 FROM outbound_parts p WHERE p.assistant_task_id=t.task_id AND p.assistant_role LIKE 'result:%%' AND p.state<>'sent')""",
                (parent[0], config.owner_id),
            ).fetchone()
        )
        if not allowed:
            from job_watcher.contracts.assistant import AssistantPlan, AnswerAction

            pending = conn.execute(
                "SELECT 1 FROM assistant_tasks WHERE owner_id=%s AND state='needs_clarification' LIMIT 1",
                (config.owner_id,),
            ).fetchone()
            plan = (
                AssistantPlan(
                    actions=[],
                    question="Which request are you confirming? Reply to its question or state the change explicitly.",
                )
                if pending
                else AssistantPlan(
                    actions=[AnswerAction(kind="answer", key="acknowledged", text="Understood.")]
                )
            )
            return queue_direct_plan(conn, update, config, plan, text, now)
    accepted = conn.execute(
        "INSERT INTO bot_updates VALUES(%s,'assistant',%s) ON CONFLICT DO NOTHING RETURNING update_id",
        (update.update_id, now),
    ).fetchone()
    if not accepted:
        return False
    ident = uuid4()
    conn.execute(
        "INSERT INTO assistant_receipts VALUES(%s,%s,%s,%s,%s,%s)",
        (
            update.update_id,
            config.owner_id,
            update.message_id,
            update.reply_to_message_id,
            text,
            now,
        ),
    )
    conn.execute(
        "INSERT INTO assistant_tasks(task_id,update_id,owner_id,next_attempt_at,settings,parent_task_id,created_at,updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            ident,
            update.update_id,
            config.owner_id,
            now,
            Jsonb(config.assistant.model_dump(mode="json")),
            parent[0] if parent else None,
            now,
            now,
        ),
    )
    queue_task_reply(conn, config, ident, "ack", "Received. I’ll work through your request.", now)
    return True


def handle_assistant_command(conn, update, config, now):
    """Explicit task controls stay responsive while inference or deployment is running."""
    from uuid import UUID

    if not config.assistant.enabled or not update.text or not binding_matches(conn, config):
        return False
    words = update.text.split()
    command = words[0].split("@")[0].casefold() if words else ""
    if command != "/cancel" or len(words) != 2:
        return False
    try:
        ident = UUID(words[1])
    except ValueError:
        return False
    row = conn.execute(
        "SELECT task_id,state FROM assistant_tasks WHERE task_id=%s AND owner_id=%s FOR UPDATE",
        (ident, config.owner_id),
    ).fetchone()
    if not row:
        return False
    if not conn.execute(
        "INSERT INTO bot_updates VALUES(%s,'assistant-cancel',%s) ON CONFLICT DO NOTHING RETURNING update_id",
        (update.update_id, now),
    ).fetchone():
        return False
    conn.execute(
        "UPDATE assistant_tasks SET cancel_requested=true,state='cancelled',lease_token=NULL,lease_until=NULL,updated_at=%s WHERE task_id=%s",
        (now, ident),
    )
    conn.execute(
        "UPDATE assistant_proposals SET state='cancelled' WHERE task_id=%s AND state='ready_to_deploy'",
        (ident,),
    )
    conn.execute(
        "UPDATE assistant_actions SET state='cancelled',outcome=%s WHERE task_id=%s AND (outcome IS NULL OR outcome->>'deferred'='true')",
        (
            Jsonb(
                {"state": "cancelled", "text": "Followup action cancelled before it was committed."}
            ),
            ident,
        ),
    )
    queue_task_reply(
        conn,
        config,
        ident,
        "cancelled",
        "Request cancelled. Already committed preferences, queued CV generation and deployments are preserved; cancellation does not undo them.",
        now,
    )
    return True


def is_short_confirmation(text):
    return text.strip().casefold().rstrip(".!") in {
        "yes",
        "no",
        "yep",
        "yeah",
        "sure",
        "ok",
        "okay",
        "go ahead",
        "do it",
        "do that",
        "yes, do it",
        "yes, do that",
        "sounds good",
        "да",
        "нет",
        "ага",
        "давай",
        "ок",
        "сделай это",
    }
