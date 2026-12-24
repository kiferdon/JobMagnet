"""Operational counters from the current service's schema only."""


def read_status(conn, service, config=None):
    status = {
        "pending_outbox": conn.execute(
            "SELECT count(*) FROM outbox WHERE published_at IS NULL"
        ).fetchone()[0],
        "unfinished_jobs": conn.execute(
            "SELECT count(*) FROM jobs WHERE state IN ('pending','processing')"
        ).fetchone()[0],
        "failed_jobs": conn.execute("SELECT count(*) FROM jobs WHERE state='failed'").fetchone()[0],
    }
    if service == "web_reader":
        failed, unfinished, unpublished = conn.execute(
            """SELECT count(*) FILTER (WHERE state='failed'),
                count(*) FILTER (WHERE state IN ('pending','processing')),
                (SELECT count(*) FROM outbox WHERE published_at IS NULL
                    AND created_at BETWEEN CURRENT_TIMESTAMP - interval '168 hours'
                    AND CURRENT_TIMESTAMP)
            FROM jobs
            WHERE state IN ('failed','pending','processing')
                AND created_at BETWEEN CURRENT_TIMESTAMP - interval '168 hours' AND CURRENT_TIMESTAMP"""
        ).fetchone()
        status["work_last_7_days"] = {
            "failed_jobs": failed,
            "unfinished_jobs": unfinished,
            "pending_outbox": unpublished,
        }
    if service == "matcher":
        status["categories"] = dict(
            conn.execute(
                """SELECT r.result->>'category',count(*) FROM results r JOIN vacancies v
            ON r.vacancy_id=v.vacancy_id AND r.vacancy_version=v.current_version
            GROUP BY r.result->>'category'"""
            ).fetchall()
        )
    if service == "application_writer":
        from datetime import UTC, datetime
        from job_watcher.application_writer.repository import writer_status
        from job_watcher.config_writer import WriterSettings

        status["writer"] = writer_status(
            conn, getattr(config, "writer", WriterSettings()), datetime.now(UTC)
        )
    from job_watcher.config_live import LiveConfig

    if isinstance(config, LiveConfig):
        status.update(live_status(conn, service, config))
    return status


def live_status(conn, service, config):
    """Only counts, cursors and trace IDs; never vacancy/profile/credential bodies."""
    from datetime import UTC, datetime

    def scalar(value):
        return value.isoformat() if isinstance(value, datetime) else value

    result = {
        "mode": "live",
        "quarantined_inputs": conn.execute("SELECT count(*) FROM quarantine").fetchone()[0],
    }
    if service == "telegram_reader":
        columns = [
            "source_id",
            "peer_id",
            "baseline_id",
            "history_cursor",
            "last_success_at",
            "last_edit_scan_at",
            "next_retry_at",
            "consecutive_failures",
            "last_error_code",
            "initialized",
        ]
        rows = conn.execute(
            "SELECT " + ",".join(columns) + " FROM telegram_source_state ORDER BY source_id"
        ).fetchall()
        result["reader_enabled"] = config.reader_enabled
        result["sources"] = [
            {name: scalar(value) for name, value in zip(columns, row, strict=True)} for row in rows
        ]
        for source in result["sources"]:
            source["needs_attention"] = source[
                "consecutive_failures"
            ] >= config.reader_limits.warning_failures or source["last_error_code"] in {
                "auth_required",
                "wrong_account",
                "peer_changed",
                "source_type_unsupported",
            }
        cooldown = conn.execute(
            "SELECT retry_at,wait_seconds,premium FROM reader_cooldown WHERE singleton AND retry_at > CURRENT_TIMESTAMP"
        ).fetchone()
        if cooldown:
            result["reader_cooldown"] = dict(
                retry_at=scalar(cooldown[0]), wait_seconds=cooldown[1], premium=cooldown[2]
            )
        scan_state = conn.execute(
            "SELECT incident_started_at FROM reader_scan_health WHERE singleton"
        ).fetchone()
        if scan_state and scan_state[0]:
            result["scan_incident_started_at"] = scalar(scan_state[0])
        result["unavailable_messages"] = conn.execute(
            "SELECT count(*) FROM telegram_message_state WHERE unavailable"
        ).fetchone()[0]
        result["recent_publications"] = [
            {"source_id": source, "correlation_id": correlation, "observed_at": observed}
            for source, correlation, observed in conn.execute("""SELECT e->'payload'->>'source_id',e->>'correlation_id',e->>'occurred_at'
            FROM(SELECT convert_from(body,'UTF8')::jsonb AS e FROM outbox WHERE routing_key='publication.observed' ORDER BY created_at DESC LIMIT 100) t
            WHERE e->>'schema_version'='2' """).fetchall()
        ]
    elif service == "web_reader":
        row = conn.execute(
            "SELECT next_request_at,blocked_code,last_error_code,last_account_check_at,account FROM hirify_api_state WHERE singleton"
        ).fetchone()
        result["hirify"] = {
            "enabled": config.hirify_enabled,
            "cached_jobs": conn.execute("SELECT count(*) FROM hirify_cache").fetchone()[0],
            "next_request_at": scalar(row[0]),
            "blocked_code": row[1],
            "last_error_code": row[2],
            "last_account_check_at": scalar(row[3]),
            "quota": row[4].get("quota", {}),
            "webhook_enabled": config.hirify_webhook_enabled,
            "webhooks_received": conn.execute(
                "SELECT count(*) FROM hirify_webhook_deliveries"
            ).fetchone()[0],
        }
    elif service == "matcher":
        from job_watcher.matcher.semantic_repository import semantic_status

        result["codex"] = semantic_status(conn, config.codex, datetime.now(UTC))
        result["live_evaluations"] = conn.execute(
            "SELECT count(*) FROM live_evaluations"
        ).fetchone()[0]
        result["active_profiles"] = sum(
            profile.enabled and profile.reviewed for profile in config.profiles
        )
        result["unreviewed_profiles"] = sum(
            profile.enabled and not profile.reviewed for profile in config.profiles
        )
    elif service == "telegram_bot":
        result["delivery_parts"] = dict(
            conn.execute("SELECT state,count(*) FROM outbound_parts GROUP BY state").fetchall()
        )
        control = conn.execute(
            "SELECT owner_user_id,destination_chat_id,notification_bot_id,bound,paused FROM bot_control WHERE singleton"
        ).fetchone()
        result["binding_conflict"] = bool(
            control
            and control[:3]
            != (config.owner_user_id, config.destination_chat_id, config.notification_bot_id)
        )
        result["bound"] = bool(control and control[3] and not result["binding_conflict"])
        result["paused"] = bool(control and control[4])
        result["notifications_enabled"] = config.notifications_enabled
        schedule = conn.execute(
            "SELECT schedule_version,next_run_at FROM digest_schedule_state WHERE singleton"
        ).fetchone()
        result["digests"] = {
            "enabled": config.digest_schedule.enabled,
            "timezone": config.timezone,
            "schedule_version": schedule[0] if schedule else config.digest_schedule.version,
            "next_run_at": scalar(schedule[1]) if schedule else None,
            "recent_runs": [
                dict(
                    run_id=str(run_id),
                    scheduled_at=scalar(due),
                    state=state,
                    failed_parts=failed,
                    sent_parts=sent,
                    uncertain_parts=uncertain,
                    error_codes=codes,
                )
                for run_id, due, state, failed, sent, uncertain, codes in conn.execute(
                    """SELECT d.run_id,d.scheduled_at,d.state,p.failed,p.sent,p.uncertain,p.codes
                    FROM (SELECT * FROM digest_runs ORDER BY created_at DESC LIMIT 10) d
                    CROSS JOIN LATERAL (
                        SELECT count(*) FILTER (WHERE state='failed') AS failed,
                            count(*) FILTER (WHERE state='sent') AS sent,
                            count(*) FILTER (WHERE state='uncertain') AS uncertain,
                            coalesce(array_agg(DISTINCT last_error_code ORDER BY last_error_code)
                                FILTER (WHERE state IN ('failed','pending','uncertain')
                                    AND last_error_code IS NOT NULL), '{}') AS codes
                        FROM outbound_parts WHERE digest_run_id=d.run_id
                    ) p ORDER BY d.created_at DESC"""
                ).fetchall()
            ],
        }
        monitor = conn.execute(
            "SELECT enabled,desired_revision,confirmed_revision,last_error_code,next_attempt_at FROM monitor_sessions WHERE singleton"
        ).fetchone()
        result["monitor"] = (
            dict(
                enabled=monitor[0],
                pending_revision=monitor[1] > monitor[2],
                last_error_code=monitor[3],
                next_attempt_at=scalar(monitor[4]),
            )
            if monitor
            else {"enabled": False}
        )
        blocked = conn.execute(
            "SELECT blocked_code,next_send_at FROM bot_send_state WHERE singleton"
        ).fetchone()
        result["send_blocked_code"] = blocked[0] if blocked else None
        result["next_send_at"] = scalar(blocked[1]) if blocked else None
        from job_watcher.telegram_bot.policy import NotificationPolicy, next_allowed_send
        from job_watcher.telegram_bot.delivery_repository import (
            SNAPSHOT_APPROVED_SQL,
            approved_profile_versions,
        )
        from psycopg.types.json import Jsonb

        now = datetime.now(UTC)
        allowed = next_allowed_send(
            now,
            NotificationPolicy(
                timezone=config.timezone,
                quiet_hours=config.quiet_hours,
                enabled=config.notifications_enabled,
                paused=result["paused"],
            ),
        )
        result["oldest_eligible_age_seconds"] = None
        if result["bound"] and (not blocked or (blocked[0] is None and blocked[1] <= now)):
            row = conn.execute(
                """SELECT CASE WHEN count(*)>0 THEN
                GREATEST(0,extract(epoch FROM (%s-min(p.created_at))))::double precision END
                FROM outbound_parts p LEFT JOIN live_delivery_snapshots s USING(snapshot_id)
                WHERE p.state IN ('pending','uncertain') AND p.next_attempt_at<=%s
                AND p.destination_chat_id=%s AND p.notification_bot_id=%s
                AND (p.purpose='control' OR (%s AND s.selected))
                AND NOT EXISTS(SELECT 1 FROM outbound_parts prior
                    WHERE prior.part_index<p.part_index AND prior.state!='sent'
                    AND ((p.snapshot_id IS NOT NULL AND prior.snapshot_id=p.snapshot_id)
                        OR (p.bot_update_id IS NOT NULL AND prior.bot_update_id=p.bot_update_id)))"""
                + " AND "
                + SNAPSHOT_APPROVED_SQL,
                (
                    now,
                    now,
                    config.destination_chat_id,
                    config.notification_bot_id,
                    allowed is not None and allowed <= now,
                    Jsonb(approved_profile_versions(config)),
                ),
            ).fetchone()
            result["oldest_eligible_age_seconds"] = row[0]
        poll = conn.execute(
            """SELECT next_retry_at,last_error_code,consecutive_failures,last_success_at
            FROM bot_poll_state WHERE singleton"""
        ).fetchone()
        result["poller"] = (
            {
                "next_retry_at": scalar(poll[0]),
                "last_error_code": poll[1],
                "consecutive_failures": poll[2],
                "last_success_at": scalar(poll[3]),
            }
            if poll
            else None
        )
        result["confirmed_alerts"] = [
            {
                "delivery_id": str(delivery),
                "correlation_id": str(correlation),
                "confirmed_at": scalar(confirmed),
                "latency_seconds": latency,
            }
            for delivery, correlation, confirmed, latency in conn.execute("""SELECT s.delivery_id,p.correlation_id,max(p.sent_at),
            extract(epoch FROM (max(p.sent_at)-(s.payload->>'discovered_at')::timestamptz))::double precision
            FROM live_delivery_snapshots s JOIN outbound_parts p ON p.snapshot_id=s.snapshot_id
            WHERE s.selected AND p.purpose='alert' GROUP BY s.snapshot_id,s.delivery_id,p.correlation_id,s.payload
            HAVING bool_and(p.state='sent') ORDER BY max(p.sent_at) DESC LIMIT 100""").fetchall()
        ]
    return result


def safe_error_code(error):
    known = {
        "database_unavailable",
        "auth_required",
        "wrong_account",
        "peer_changed",
        "source_type_unsupported",
        "user_account_required",
        "source_not_configured",
        "source_unavailable",
        "source_disconnected",
        "flood_wait",
        "update_overflow",
        "unexpected_edit_target",
        "reader_stopped",
        "update_stream_stopped",
        "rate_limited",
        "api_unavailable",
        "invalid_response",
        "oversize_response",
        "invalid_identity",
        "invalid_confirmation",
        "invalid_updates",
        "transport_failure",
        "unauthorized",
        "destination_forbidden",
        "endpoint_not_found",
        "bad_request",
        "webhook_conflict",
        "bot_identity_mismatch",
    }
    code = getattr(error, "code", None)
    if isinstance(code, str) and code.startswith("hirify_"):
        from .jobs import JobFailure

        if isinstance(error, JobFailure):
            return code
    return code if isinstance(code, str) and code in known else type(error).__name__
