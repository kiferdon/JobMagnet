"""Owner incident notices use the existing durable notification sender."""

from zoneinfo import ZoneInfo
from uuid import uuid4

from psycopg.types.json import Jsonb
from job_watcher.infrastructure.daily_health import claim_daily_health_check

from .health_report import queue_health_parts


def stamp(config, value):
    return value.astimezone(ZoneInfo(config.timezone)).strftime("%Y-%m-%d %H:%M %Z")


def queue_incident(conn, config, now, incident_id, snapshot, body, *, origin_event_id=None):
    inserted = conn.execute(
        """INSERT INTO health_reports(request_id,owner_id,trigger,requested_at,window_end,window_days,
            state,received_at,snapshot,body)
        VALUES (%s,%s,'incident',%s,%s,1,'ready',%s,%s,%s) ON CONFLICT DO NOTHING RETURNING request_id""",
        (incident_id, config.owner_id, now, now, now, Jsonb(snapshot), body),
    ).fetchone()
    if inserted:
        queue_health_parts(
            conn, config, now, incident_id, origin_event_id or incident_id, incident_id, body
        )
    return bool(inserted)


def accept_reader_incident(conn, event, config, now):
    incident = event.payload
    if not incident.stalled_sources:
        return False
    accepted = conn.execute(
        """INSERT INTO reader_incident_notice_state(last_event_at) VALUES (%s)
        ON CONFLICT(singleton) DO UPDATE SET last_event_at=EXCLUDED.last_event_at
        WHERE EXCLUDED.last_event_at > reader_incident_notice_state.last_event_at RETURNING singleton""",
        (event.occurred_at,),
    ).fetchone()
    if not accepted:
        return False
    body = f"Telegram scans stalled for {incident.stalled_sources} of {incident.total_sources} sources."
    if incident.oldest_scan_at:
        body += f"\nOldest successful scan {stamp(config, incident.oldest_scan_at)}."
    if incident.codes:
        body += "\nErrors " + ", ".join(incident.codes) + "."
    if incident.retry_at:
        body += f"\nTelegram wait {incident.wait_seconds} seconds. Retry after {stamp(config, incident.retry_at)}."
    return queue_incident(
        conn,
        config,
        now,
        event.event_id,
        incident.model_dump(mode="json"),
        body,
        origin_event_id=event.event_id,
    )


def check_delivery_health(conn, config, now):
    since = claim_daily_health_check(conn, config, now)
    if since is None:
        return False
    digests, reports, codes = conn.execute(
        """SELECT count(DISTINCT p.digest_run_id),
            count(DISTINCT h.request_id) FILTER (WHERE h.trigger='scheduled'),
            coalesce(array_agg(DISTINCT p.last_error_code)
                FILTER (WHERE p.last_error_code ~ '^[a-z0-9_]{1,80}$'), '{}')
        FROM outbound_parts p LEFT JOIN health_reports h ON h.request_id=p.health_report_id
        WHERE p.state='failed' AND (p.digest_run_id IS NOT NULL OR h.trigger='scheduled')
            AND coalesce((SELECT max(a.completed_at) FROM outbound_attempts a WHERE a.part_id=p.part_id),
                p.request_started_at,p.created_at)>%s""",
        (since,),
    ).fetchone()
    if not (digests or reports):
        return False
    failures = {"scheduled_digests": digests, "scheduled_health_reports": reports}
    body = f"Telegram delivery failures\nScheduled digests failed: {digests}\nScheduled health reports failed: {reports}"
    if codes:
        body += "\nErrors " + ", ".join(sorted(codes)) + "."
    return queue_incident(conn, config, now, uuid4(), failures, body)
