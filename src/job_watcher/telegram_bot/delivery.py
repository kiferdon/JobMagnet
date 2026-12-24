"""External sends occur between durable claim and fenced outcome transactions."""

from contextlib import contextmanager
from datetime import timedelta
import re
from typing import Literal
from uuid import uuid4

from pydantic import Field, field_validator

from job_watcher.contracts.base import WireModel
from job_watcher.contracts.events import EventEnvelope, FailurePayload
from job_watcher.infrastructure.database import connect_database, transaction
from job_watcher.infrastructure.jobs import LeaseLost, assert_lease
from job_watcher.infrastructure.outbox import enqueue_event
from .api import BotApiError
from job_watcher.application_writer.artifact_client import ArtifactError
from .delivery_repository import claim_part, complete_part
from .policy import (
    MAX_SERVER_WAIT_SECONDS,
    NotificationPolicy,
    next_allowed_send,
    wait_is_stale,
)
from .rendering import split_notification

__all__ = [
    "send_once",
    "split_notification",
    "mark_part_outcome",
    "recover_sending_parts",
    "replay_delivery",
]


class SendOutcome(WireModel):
    cleanup_outcome: Literal["deleted", "cleared"] | None = None
    kind: Literal["sent", "uncertain", "retryable", "rate_limited", "permanent"]
    message_id: int | None = Field(default=None, gt=0)
    error_code: str = "send_failure"
    retry_after: int = Field(default=0, ge=0, le=2147483647)

    @field_validator("error_code")
    @classmethod
    def safe_code(cls, value):
        return value if re.fullmatch(r"[a-z0-9_]{1,80}", value) else "send_failure"


def publish_failure(conn, part_id, now, error_code):
    row = conn.execute(
        "SELECT origin_event_id,correlation_id,attempt_count FROM outbound_parts WHERE part_id=%s",
        (part_id,),
    ).fetchone()
    enqueue_event(
        conn,
        "processing.failed",
        EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=now,
            correlation_id=row[1],
            payload=FailurePayload(
                service="telegram_bot",
                failed_event_id=row[0],
                attempts=row[2],
                error_code=error_code,
            ),
        ),
    )


def retry_delay(config, attempt):
    return (
        config.retry.delays_seconds[min(max(0, attempt - 1), len(config.retry.delays_seconds) - 1)]
        if config.retry.delays_seconds
        else 1
    )


def mark_part_outcome(conn, claim, outcome, now, config):
    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    row = conn.execute(
        "SELECT lease_token,lease_expires_at,state FROM outbound_parts WHERE part_id=%s FOR UPDATE",
        (claim.part_id,),
    ).fetchone()
    if row is None or row[2] != "sending":
        raise LeaseLost("outbound claim lost")
    assert_lease(row[0], row[1], claim.token, now)
    if outcome.kind == "sent":
        if outcome.message_id is None:
            raise ValueError("message confirmation required")
        complete_part(conn, claim, outcome.message_id, now, cleanup_outcome=outcome.cleanup_outcome)
    else:
        delay = max(retry_delay(config, claim.attempt), outcome.retry_after)
        failed = outcome.kind == "permanent" or claim.attempt >= config.retry.max_attempts
        if failed and claim.purpose == "health" and outcome.kind in {"retryable", "rate_limited"}:
            notice = conn.execute(
                """SELECT h.requested_at FROM health_reports h JOIN outbound_parts p
                ON p.health_report_id=h.request_id WHERE p.part_id=%s AND h.trigger='incident'""",
                (claim.part_id,),
            ).fetchone()
            retry_delay_seconds = max(delay, 900)
            if notice and now + timedelta(seconds=retry_delay_seconds) <= notice[0] + timedelta(
                hours=24
            ):
                delay = retry_delay_seconds
                failed = False
        state = "failed" if failed else ("uncertain" if outcome.kind == "uncertain" else "pending")
        code = outcome.error_code
        conn.execute(
            """UPDATE outbound_parts SET state=%s,next_attempt_at=%s,last_error_code=%s,
            lease_token=NULL,lease_expires_at=NULL WHERE part_id=%s""",
            (state, now + timedelta(seconds=delay), code, claim.part_id),
        )
        conn.execute(
            """UPDATE outbound_attempts SET outcome=%s,completed_at=%s
            WHERE part_id=%s AND token=%s""",
            (outcome.kind, now, claim.part_id, claim.token),
        )
        if failed:
            publish_failure(
                conn,
                claim.part_id,
                now,
                "uncertain_delivery" if outcome.kind == "uncertain" else code,
            )
        if code in {"unauthorized", "destination_forbidden", "bot_identity_mismatch"}:
            conn.execute("UPDATE bot_send_state SET blocked_code=%s WHERE singleton", (code,))
    if claim.operation == "document" and claim.session_id:
        from .preparation_repository import plan_preparation_update

        # The vacancy card stays so CV files remain replies to it; it only shows the new state.
        plan_preparation_update(conn, claim.session_id, config, now)
    delay = max(
        config.delivery_limits.minimum_interval_seconds,
        min(outcome.retry_after, MAX_SERVER_WAIT_SECONDS),
    )
    conn.execute(
        "UPDATE bot_send_state SET next_send_at=GREATEST(next_send_at,%s) WHERE singleton",
        (now + timedelta(seconds=delay),),
    )


def recover_sending_parts(conn, now, config):
    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    expired = conn.execute(
        """SELECT part_id,lease_token,attempt_count FROM outbound_parts
        WHERE state='sending' AND lease_expires_at<=%s FOR UPDATE SKIP LOCKED""",
        (now,),
    ).fetchall()
    for part_id, token, attempt in expired:
        failed = attempt >= config.retry.max_attempts
        conn.execute(
            """UPDATE outbound_parts SET state=%s,next_attempt_at=%s,last_error_code='uncertain_lease_expired',
            lease_token=NULL,lease_expires_at=NULL WHERE part_id=%s""",
            (
                "failed" if failed else "uncertain",
                now + timedelta(seconds=retry_delay(config, attempt)),
                part_id,
            ),
        )
        conn.execute(
            "UPDATE outbound_attempts SET outcome='uncertain',completed_at=%s WHERE token=%s",
            (now, token),
        )
        if failed:
            publish_failure(conn, part_id, now, "uncertain_delivery")
    exhausted = conn.execute(
        """SELECT p.part_id FROM outbound_parts p WHERE p.state IN ('pending','uncertain')
        AND p.attempt_count>=%s AND NOT (
            p.state='pending' AND EXISTS (
                SELECT 1 FROM health_reports h WHERE h.request_id=p.health_report_id
                AND h.trigger='incident' AND GREATEST(p.next_attempt_at,%s)<=h.requested_at+interval '24 hours'
            )
        ) FOR UPDATE OF p SKIP LOCKED""",
        (config.retry.max_attempts, now),
    ).fetchall()
    for (part_id,) in exhausted:
        conn.execute(
            "UPDATE outbound_parts SET state='failed',last_error_code='attempts_exhausted' WHERE part_id=%s",
            (part_id,),
        )
        publish_failure(conn, part_id, now, "attempts_exhausted")


@contextmanager
def sender_lock(settings):
    with connect_database(settings.database) as conn:
        conn.autocommit = True
        acquired = conn.execute(
            "SELECT pg_try_advisory_lock(hashtext('job_watcher_bot_sender'))"
        ).fetchone()[0]
        yield acquired


def send_once(settings, client, clock, *, on_outcome=None, part_id=None):
    config = settings.config
    with sender_lock(settings) as acquired:
        if not acquired:
            return False
        now = clock()
        with transaction(settings.database) as conn:
            from .interaction_cleanup import reconcile_cleanup

            if part_id is None:
                reconcile_cleanup(conn, config, now)
            recover_sending_parts(conn, now, config)
            from .digests import plan_due_digest

            if part_id is None:
                plan_due_digest(conn, config, now)
                from .health_report import plan_due_health_report
                from .incidents import check_delivery_health
                from job_watcher.infrastructure.runtime_control import draining

                plan_due_health_report(conn, config, now)
                if not draining(conn):
                    check_delivery_health(conn, config, now)
        # Planning can be slow. A claim leased from the earlier time could already be
        # expired when it commits, so its completed send would be lost and resent.
        now = clock()
        with transaction(settings.database) as conn:
            conn.execute(
                """INSERT INTO bot_send_state(singleton,next_send_at) VALUES(true,%s)
                ON CONFLICT(singleton) DO NOTHING""",
                (now,),
            )
            state = conn.execute(
                "SELECT next_send_at,blocked_code FROM bot_send_state WHERE singleton FOR UPDATE"
            ).fetchone()
            if state[1] is not None or (
                state[0] > now
                and not wait_is_stale(
                    state[0], now, config.delivery_limits.minimum_interval_seconds
                )
            ):
                return False
            control = conn.execute("SELECT paused FROM bot_control WHERE singleton").fetchone()
            policy = NotificationPolicy(
                timezone=config.timezone,
                quiet_hours=config.quiet_hours,
                enabled=config.notifications_enabled,
                paused=control[0] if control else False,
            )
            allowed = next_allowed_send(now, policy)
            claim = claim_part(
                conn,
                now,
                config,
                allow_alerts=(allowed is not None and allowed <= now)
                or (
                    config.urgent_override_quiet_hours
                    and config.notifications_enabled
                    and not (control and control[0])
                ),
                allow_digests=allowed is not None and allowed <= now,
                part_id=part_id,
            )
            if claim is None:
                return False
            conn.execute(
                "UPDATE bot_send_state SET next_send_at=%s WHERE singleton",
                (now + timedelta(seconds=config.delivery_limits.minimum_interval_seconds),),
            )
        failure = None
        try:
            if client.get_me().id != config.notification_bot_id:
                raise BotApiError("bot_identity_mismatch", "permanent")
            result = perform_outbound(claim, client, config)
            outcome = SendOutcome(
                kind="sent",
                message_id=result.message_id,
                cleanup_outcome=getattr(result, "cleanup_outcome", None),
            )
        except BotApiError as error:
            failure = error
            outcome = SendOutcome(
                kind=error.kind, error_code=error.code, retry_after=error.retry_after
            )
        except ArtifactError:
            failure = BotApiError("artifact_unavailable", "retryable")
            outcome = SendOutcome(kind="retryable", error_code="artifact_unavailable")
        except ValueError:
            failure = BotApiError("invalid_outbound", "permanent")
            outcome = SendOutcome(kind="permanent", error_code="invalid_outbound")
        try:
            with transaction(settings.database) as conn:
                mark_part_outcome(conn, claim, outcome, clock(), config)
        except LeaseLost:
            # A new owner or expired claim decides recovery; never overwrite it.
            return True
        if on_outcome is not None:
            on_outcome(failure)
        return True


def replay_delivery(conn, delivery_id, now):
    return (
        conn.execute(
            """UPDATE outbound_parts SET state='pending',attempt_count=0,
        next_attempt_at=%s,lease_token=NULL,lease_expires_at=NULL,last_error_code=NULL
        WHERE (delivery_id=%s OR digest_run_id=%s OR health_report_id=%s)
        AND state IN ('failed','uncertain')""",
            (now, delivery_id, delivery_id, delivery_id),
        ).rowcount
        > 0
    )


def perform_outbound(claim, client, config, *, artifacts=None):
    if claim.operation == "delete":
        from .api import SendResult

        try:
            return client.delete_message(claim.target_message_id, claim.destination)
        except BotApiError as error:
            if error.code != "message_undeletable":
                raise
            markup = {"inline_keyboard": []}
            if (claim.reply_markup or {}).get("force_reply"):
                markup["force_reply"] = True
            client.edit_message(
                claim.target_message_id,
                claim.destination,
                "Action complete.",
                reply_markup=markup,
            )
            return SendResult(claim.target_message_id, "cleared")
    formatting = {"parse_mode": claim.parse_mode} if claim.parse_mode else {}
    if claim.reply_markup and (
        claim.reply_markup.get("inline_keyboard") or claim.reply_markup.get("force_reply")
    ):
        formatting["reply_markup"] = claim.reply_markup
    if claim.operation == "edit":
        try:
            return client.edit_message(
                claim.target_message_id,
                claim.destination,
                claim.body,
                reply_markup=claim.reply_markup,
                **({"parse_mode": claim.parse_mode} if claim.parse_mode else {}),
            )
        except BotApiError as error:
            if error.code != "message_uneditable":
                raise
            return client.send_message(claim.destination, claim.body, **formatting)
    if claim.reply_to_message_id:
        formatting["reply_to_message_id"] = claim.reply_to_message_id
    if claim.operation == "document":
        from .artifact_client import create_artifact_client
        from job_watcher.contracts.applications import ArtifactMetadata

        item = ArtifactMetadata.model_validate_json(__import__("json").dumps(claim.artifact))
        if item.owner_id != config.owner_id or item.kind not in {"pdf", "latex"}:
            raise ValueError("invalid artifact owner or kind")
        data = (artifacts or create_artifact_client(config)).download(item)
        formatting.pop("parse_mode", None)
        try:
            return client.send_document(
                claim.destination, data, item.filename, caption=claim.body, **formatting
            )
        except BotApiError as error:
            if error.code != "reply_target_missing" or "reply_to_message_id" not in formatting:
                raise
            formatting.pop("reply_to_message_id")
            return client.send_document(
                claim.destination, data, item.filename, caption=claim.body, **formatting
            )
    return client.send_message(claim.destination, claim.body, **formatting)
