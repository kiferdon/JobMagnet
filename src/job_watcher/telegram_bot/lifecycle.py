"""Durable availability notices; shutdown delivery is best effort within service grace."""

from time import monotonic, sleep
from uuid import uuid4, uuid5
from zoneinfo import ZoneInfo

from job_watcher.infrastructure.database import transaction
from .control import binding_matches
from .delivery import sender_lock, send_once


def _supersede_lifecycle(conn, config, keep_part_id, now):
    # Caller holds the same session lock as the transport. No superseded send
    # can still be in flight, including after a previous sender process died.
    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    conn.execute(
        """UPDATE outbound_attempts a SET outcome='uncertain',completed_at=%s
        FROM outbound_parts p WHERE a.part_id=p.part_id AND a.completed_at IS NULL
        AND p.purpose='lifecycle' AND p.part_id!=%s AND p.destination_chat_id=%s
        AND p.notification_bot_id=%s AND p.state='sending'""",
        (now, keep_part_id, config.destination_chat_id, config.notification_bot_id),
    )
    conn.execute(
        """UPDATE outbound_parts SET state='superseded',last_error_code='lifecycle_superseded',
        lease_token=NULL,lease_expires_at=NULL
        WHERE purpose='lifecycle' AND part_id!=%s AND destination_chat_id=%s
        AND notification_bot_id=%s AND state IN ('pending','uncertain','sending')""",
        (keep_part_id, config.destination_chat_id, config.notification_bot_id),
    )


def _queue_lifecycle(conn, config, run_id, phase, now):
    part_id = uuid5(run_id, phase)
    _supersede_lifecycle(conn, config, part_id, now)
    stamp = now.astimezone(ZoneInfo(config.timezone)).strftime("%Y-%m-%d %H:%M:%S %Z")
    body = (
        f"Bot online — {stamp}.\nUse /menu for commands or /status for current state."
        if phase == "startup"
        else f"Bot stopping — {stamp}.\nCommands will be available when the bot starts again."
    )
    conn.execute(
        """INSERT INTO outbound_parts(part_id,purpose,part_index,destination_chat_id,
        notification_bot_id,body,origin_event_id,correlation_id,next_attempt_at,created_at,
        lifecycle_run_id,lifecycle_phase)
        VALUES(%s,'lifecycle',0,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (
            part_id,
            config.destination_chat_id,
            config.notification_bot_id,
            body,
            run_id,
            run_id,
            now,
            now,
            run_id,
            phase,
        ),
    )
    return part_id


class BotLifecycle:
    def __init__(self, settings, *, started_at):
        self.settings = settings
        self.started_at = started_at
        self.run_id = uuid4()
        self.started = False

    def _valid_config(self):
        config = self.settings.config
        return bool(
            config.owner_user_id
            and config.notification_bot_id
            and config.destination_chat_id == config.owner_user_id
        )

    def startup(self, now):
        if self.started:
            return True
        if not self._valid_config():
            return False
        with sender_lock(self.settings) as acquired:
            if not acquired:
                return False
            with transaction(self.settings.database) as conn:
                if not binding_matches(conn, self.settings.config):
                    return False
                # Retire old availability before any normal sender work, even
                # when this run is still waiting for its first successful poll.
                _supersede_lifecycle(conn, self.settings.config, uuid5(self.run_id, "startup"), now)
                poll = conn.execute(
                    "SELECT last_success_at,last_error_code FROM bot_poll_state WHERE singleton"
                ).fetchone()
                if not poll or poll[0] is None or poll[0] < self.started_at or poll[1]:
                    return False
                _queue_lifecycle(conn, self.settings.config, self.run_id, "startup", now)
        self.started = True
        return True

    def shutdown(self, now):
        if not self.started or not self._valid_config():
            return None
        with sender_lock(self.settings) as acquired:
            if not acquired:
                return None
            with transaction(self.settings.database) as conn:
                if not binding_matches(conn, self.settings.config):
                    return None
                return _queue_lifecycle(conn, self.settings.config, self.run_id, "shutdown", now)

    def send_shutdown(self, client, clock, *, budget_seconds=5):
        part_id = self.shutdown(clock())
        if part_id is None:
            return
        deadline = monotonic() + budget_seconds
        # Supervisor grace bounds database waits and the complete child process.
        # Short requests leave room for persistence before that deadline.
        client.timeout = min(client.timeout, 2)
        while monotonic() < deadline:
            if send_once(self.settings, client, clock, part_id=part_id):
                return
            sleep(min(0.2, max(0, deadline - monotonic())))
