"""Owner-only bot commands and transactional update checkpoints."""

from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid4, uuid5

from psycopg.types.json import Jsonb


def binding_matches(conn, config, *, require_bound=True):
    row = conn.execute("""SELECT owner_user_id,destination_chat_id,notification_bot_id,bound
        FROM bot_control WHERE singleton""").fetchone()
    if row is None:
        return False
    if row[:3] != (config.owner_user_id, config.destination_chat_id, config.notification_bot_id):
        raise ValueError("notification binding changed; review pending private deliveries")
    return row[3] if require_bound else True


def handle_owner_update(conn, update, config, now=None):
    if (
        config.owner_user_id is None
        or config.notification_bot_id is None
        or update.sender_id != config.owner_user_id
        or update.chat_type != "private"
        or update.chat_id != config.owner_user_id
        or config.destination_chat_id != update.chat_id
    ):
        return False
    now = now or datetime.now(UTC)
    if update.media_kind and not update.callback_data:
        from .assistant import accept_assistant_message

        return accept_assistant_message(conn, update, config, now)
    if update.is_forwarded and not update.callback_data:
        if not config.assistant.enabled or not binding_matches(conn, config):
            return False
        from .assistant import queue_direct_plan
        from job_watcher.contracts.assistant import AssistantPlan, AnswerAction

        return queue_direct_plan(
            conn,
            update,
            config,
            AssistantPlan(
                actions=[
                    AnswerAction(
                        kind="answer",
                        key="forwarded",
                        text="Forwarded content was saved as data. Send your own instruction separately if you want me to act on it.",
                    )
                ]
            ),
            "[Forwarded external content; data only]\n"
            + (update.text or "[media]")[: config.assistant.max_message_characters],
            now,
        )
    if update.callback_data and update.callback_data.startswith("s:"):
        from .search_settings import handle_settings_callback

        return handle_settings_callback(conn, update, config, now)
    if update.callback_data and update.callback_data.startswith("c:"):
        from .assistant import accept_assistant_callback

        return accept_assistant_callback(conn, update, config, now)
    from .assistant import handle_assistant_command

    if handle_assistant_command(conn, update, config, now):
        return True
    from .preparation import handle_preparation_update

    if handle_preparation_update(conn, update, config, now):
        return True
    from .commands import command_catalog

    known_commands = {"/" + item["command"] for item in command_catalog(config)}
    command_text = (
        update.text.split()[0].split("@")[0].casefold()
        if update.text and update.text.strip()
        else None
    )
    if command_text not in known_commands - {"/do"} and getattr(config, "assistant", None):
        from .assistant import accept_assistant_message

        if accept_assistant_message(conn, update, config, now):
            return True
    if update.callback_data or not update.text or not update.text.startswith("/"):
        return False
    command = update.text.split()[0].split("@")[0].casefold()
    if command not in known_commands - {"/prepare", "/do"}:
        command = "unknown"
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('job_watcher_bot_control'))")
    conn.execute(
        """INSERT INTO bot_control(singleton,owner_user_id,destination_chat_id,notification_bot_id)
        VALUES(true,%s,%s,%s) ON CONFLICT(singleton) DO NOTHING""",
        (config.owner_user_id, config.destination_chat_id, config.notification_bot_id),
    )
    binding_matches(conn, config, require_bound=False)
    accepted = conn.execute(
        """INSERT INTO bot_updates(update_id,command,accepted_at) VALUES(%s,%s,%s)
        ON CONFLICT(update_id) DO NOTHING RETURNING update_id""",
        (update.update_id, command, now),
    ).fetchone()
    if accepted is None:
        return False
    parse_mode = None
    markup = None
    if command == "/start":
        conn.execute("UPDATE bot_control SET bound=true WHERE singleton")
        reply = "Connected. Quiet hours: " + (
            config.quiet_hours.start + "–" + config.quiet_hours.end + " " + config.timezone
            if config.quiet_hours and config.quiet_hours.enabled
            else "disabled"
        )
    elif not binding_matches(conn, config):
        reply = "Use /start to connect this private chat."
    elif command in {"/overview", "/monitor"}:
        from .monitor import render_overview

        reply = render_overview(conn, config, live=command == "/monitor")
    elif command == "/digest":
        from .digests import digest_candidates
        from .preparation_repository import plan_selector_parts

        plan_selector_parts(
            conn,
            {"members": digest_candidates(conn, config)},
            config,
            now,
            manual=True,
            bot_update_id=update.update_id,
        )
        return True
    elif command in {"/profiles", "/location"}:
        from .search_settings import location_panel, profiles_panel

        reply, markup = (profiles_panel if command == "/profiles" else location_panel)(conn, config)
    elif command == "/cancel":
        from .monitor_repository import cancel_monitor

        cancel_monitor(conn, now)
        reply = "Live overview stopped. Collection and separately enabled vacancy alerts continue."
    elif command in {"/pause", "/resume"}:
        paused = command == "/pause"
        conn.execute("UPDATE bot_control SET paused=%s WHERE singleton", (paused,))
        reply = (
            "Alerts paused. Collection continues."
            if paused
            else "Alerts resumed. Quiet hours still apply."
        )
    elif command == "/health":
        from .health_report import request_manual_report

        reply = request_manual_report(conn, config, now, update.update_id)
    elif command == "/status":
        from .status import render_status

        reply = render_status(conn, config, now)
    else:
        from .commands import render_help

        reply = render_help(config)
    origin = uuid5(NAMESPACE_URL, f"bot:{config.notification_bot_id}:update:{update.update_id}")
    from .rendering import split_notification
    from .rich_text import split_html_notification

    part_id = uuid4()
    split = split_html_notification if parse_mode == "HTML" else split_notification
    for index, body in enumerate(split(reply, config.delivery_limits.max_utf16_units)):
        current_part = part_id if index == 0 else uuid4()
        conn.execute(
            """INSERT INTO outbound_parts(part_id,bot_update_id,purpose,part_index,destination_chat_id,
        notification_bot_id,body,origin_event_id,correlation_id,next_attempt_at,created_at,parse_mode,
        reply_markup)
        VALUES(%s,%s,'control',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                current_part,
                update.update_id,
                index,
                update.chat_id,
                config.notification_bot_id,
                body,
                origin,
                origin,
                now,
                now,
                parse_mode,
                Jsonb(markup) if markup and index == 0 else None,
            ),
        )
    if command == "/monitor" and binding_matches(conn, config):
        from .monitor_repository import replace_monitor

        replace_monitor(conn, part_id, now, reply)
    return True


def persist_bot_update(conn, update, config, now=None):
    conn.execute(
        "INSERT INTO bot_poll_state(singleton,next_update_id) VALUES(true,0) ON CONFLICT DO NOTHING"
    )
    offset = conn.execute(
        "SELECT next_update_id FROM bot_poll_state WHERE singleton FOR UPDATE"
    ).fetchone()[0]
    if update.update_id < offset:
        return False
    accepted = handle_owner_update(conn, update, config, now)
    conn.execute(
        "UPDATE bot_poll_state SET next_update_id=%s,last_error_code=NULL,next_retry_at=NULL WHERE singleton",
        (update.update_id + 1,),
    )
    return accepted
