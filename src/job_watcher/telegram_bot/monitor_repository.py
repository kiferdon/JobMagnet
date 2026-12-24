"""Durable single overview generation, retry snapshot and fenced edit audit."""

from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from job_watcher.infrastructure.jobs import LeaseLost, assert_lease
from .policy import NotificationPolicy, next_allowed_send, wait_is_stale


def digest(body):
    return sha256(body.encode()).hexdigest()


def cancel_monitor(conn, now):
    row = conn.execute(
        "SELECT generation,anchor_part_id FROM monitor_sessions WHERE singleton FOR UPDATE"
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE monitor_attempts SET outcome='cancelled_uncertain',completed_at=%s WHERE generation=%s AND outcome IS NULL",
            (now, row[0]),
        )
        conn.execute(
            """UPDATE outbound_parts SET state='superseded',last_error_code='monitor_cancelled',
            lease_token=NULL,lease_expires_at=NULL
            WHERE part_id=%s AND state IN ('pending','uncertain','sending')""",
            (row[1],),
        )
        conn.execute(
            """UPDATE outbound_attempts SET outcome='cancelled_uncertain',completed_at=%s
            WHERE part_id=%s AND outcome IS NULL""",
            (now, row[1]),
        )
        conn.execute(
            "UPDATE monitor_sessions SET enabled=false,generation=%s,lease_token=NULL,lease_expires_at=NULL WHERE singleton",
            (uuid4(),),
        )


def replace_monitor(conn, anchor_part_id, now, body):
    cancel_monitor(conn, now)
    conn.execute(
        """INSERT INTO monitor_sessions(singleton,generation,anchor_part_id,confirmed_hash,next_attempt_at)
      VALUES(true,%s,%s,%s,%s) ON CONFLICT(singleton) DO UPDATE SET
      generation=EXCLUDED.generation,anchor_part_id=EXCLUDED.anchor_part_id,confirmed_hash=EXCLUDED.confirmed_hash,
      next_attempt_at=EXCLUDED.next_attempt_at,enabled=true,desired_revision=1,confirmed_revision=0,
      pending_revision=NULL,pending_body=NULL,attempt_count=0,lease_token=NULL,lease_expires_at=NULL,last_error_code=NULL""",
        (uuid4(), anchor_part_id, digest(body), now),
    )


def dirty_monitor(conn):
    conn.execute(
        "UPDATE monitor_sessions SET desired_revision=desired_revision+1 WHERE singleton AND enabled"
    )


@dataclass(frozen=True)
class MonitorClaim:
    generation: object
    revision: int
    token: object
    message_id: int
    body: str = field(repr=False)
    attempt: int = 1


def claim_current(conn, claim, now):
    row = conn.execute(
        "SELECT generation,enabled,lease_token,lease_expires_at FROM monitor_sessions WHERE singleton"
    ).fetchone()
    return bool(
        row
        and row[0] == claim.generation
        and row[1]
        and row[2] == claim.token
        and row[3]
        and row[3] > now
    )


def claim_edit(conn, now, config):
    from .control import binding_matches
    from .monitor import render_overview

    if not binding_matches(conn, config):
        return None
    paused = conn.execute("SELECT paused FROM bot_control WHERE singleton").fetchone()[0]
    eligible = next_allowed_send(
        now,
        NotificationPolicy(
            timezone=config.timezone,
            quiet_hours=config.quiet_hours,
            enabled=config.notifications_enabled,
            paused=paused,
        ),
    )
    if eligible is None or eligible > now:
        return None
    conn.execute(
        "INSERT INTO bot_send_state(singleton,next_send_at) VALUES(true,%s) ON CONFLICT DO NOTHING",
        (now,),
    )
    gate = conn.execute(
        "SELECT next_send_at,blocked_code FROM bot_send_state WHERE singleton FOR UPDATE"
    ).fetchone()
    if gate[1] or (
        gate[0] > now
        and not wait_is_stale(gate[0], now, config.delivery_limits.minimum_interval_seconds)
    ):
        return None
    row = conn.execute(
        """SELECT m.generation,m.desired_revision,m.confirmed_revision,m.confirmed_hash,
        m.pending_revision,m.pending_body,m.attempt_count,m.next_attempt_at,m.lease_token,m.lease_expires_at,
        p.telegram_message_id FROM monitor_sessions m JOIN outbound_parts p ON p.part_id=m.anchor_part_id
        WHERE m.singleton AND m.enabled AND p.state='sent' AND p.notification_bot_id=%s AND p.destination_chat_id=%s
        FOR UPDATE OF m""",
        (config.notification_bot_id, config.destination_chat_id),
    ).fetchone()
    if not row:
        return None
    (
        generation,
        desired,
        confirmed,
        known_hash,
        pending,
        body,
        attempts,
        due,
        old_token,
        expires,
        message_id,
    ) = row
    if due > now:
        return None
    if old_token:
        if expires and expires > now:
            return None
        conn.execute(
            "UPDATE monitor_attempts SET outcome='uncertain',completed_at=%s WHERE token=%s AND outcome IS NULL",
            (now, old_token),
        )
    if attempts >= config.retry.max_attempts:
        conn.execute(
            "UPDATE monitor_sessions SET enabled=false,last_error_code='attempts_exhausted',lease_token=NULL WHERE singleton"
        )
        return None
    if pending is None:
        if desired <= confirmed:
            return None
        body = render_overview(conn, config, live=True)
        if digest(body) == known_hash:
            conn.execute(
                "UPDATE monitor_sessions SET confirmed_revision=desired_revision,lease_token=NULL,lease_expires_at=NULL WHERE singleton"
            )
            return None
        pending = desired
    token = uuid4()
    conn.execute(
        """UPDATE monitor_sessions SET pending_revision=%s,pending_body=%s,attempt_count=attempt_count+1,
      lease_token=%s,lease_expires_at=%s WHERE singleton""",
        (pending, body, token, now + timedelta(seconds=config.delivery_limits.lease_seconds)),
    )
    conn.execute(
        "INSERT INTO monitor_attempts(token,generation,revision,started_at) VALUES(%s,%s,%s,%s)",
        (token, generation, pending, now),
    )
    conn.execute(
        "UPDATE bot_send_state SET next_send_at=%s WHERE singleton",
        (now + timedelta(seconds=config.delivery_limits.minimum_interval_seconds),),
    )
    return MonitorClaim(generation, pending, token, message_id, body, attempts + 1)


def finish_edit(conn, claim, now, config, error=None):
    from .delivery import retry_delay

    row = conn.execute(
        "SELECT generation,lease_token,lease_expires_at FROM monitor_sessions WHERE singleton FOR UPDATE"
    ).fetchone()
    if not row or row[0] != claim.generation:
        raise LeaseLost("monitor generation changed")
    assert_lease(row[1], row[2], claim.token, now)
    if error is None:
        conn.execute(
            """UPDATE monitor_sessions SET confirmed_revision=%s,confirmed_hash=%s,
          pending_revision=NULL,pending_body=NULL,attempt_count=0,lease_token=NULL,lease_expires_at=NULL,
          last_error_code=NULL,next_attempt_at=%s WHERE singleton""",
            (claim.revision, digest(claim.body), now + timedelta(seconds=2)),
        )
        outcome = "sent"
        delay = 2
    else:
        failed = error.kind == "permanent" or claim.attempt >= config.retry.max_attempts
        delay = max(retry_delay(config, claim.attempt), error.retry_after, 2)
        conn.execute(
            """UPDATE monitor_sessions SET enabled=%s,last_error_code=%s,
          lease_token=NULL,lease_expires_at=NULL,next_attempt_at=%s WHERE singleton""",
            (not failed, error.code, now + timedelta(seconds=delay)),
        )
        if error.code in {"unauthorized", "destination_forbidden", "bot_identity_mismatch"}:
            conn.execute("UPDATE bot_send_state SET blocked_code=%s WHERE singleton", (error.code,))
        outcome = error.kind
    conn.execute(
        "UPDATE monitor_attempts SET outcome=%s,completed_at=%s WHERE token=%s",
        (outcome, now, claim.token),
    )
    conn.execute(
        "UPDATE bot_send_state SET next_send_at=GREATEST(next_send_at,%s) WHERE singleton",
        (now + timedelta(seconds=max(config.delivery_limits.minimum_interval_seconds, delay)),),
    )
