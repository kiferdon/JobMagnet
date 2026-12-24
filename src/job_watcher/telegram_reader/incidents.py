"""Report stalled source scans once per incident at the daily health check."""

from datetime import timedelta
import re
from uuid import uuid4

from job_watcher.contracts.events import EventEnvelope
from job_watcher.contracts.incidents import READER_SCAN_ROUTE, ReaderScanIncident
from job_watcher.infrastructure.daily_health import claim_daily_health_check
from job_watcher.infrastructure.outbox import enqueue_event


def check_scan_health(conn, config, now):
    sources = [
        source.id for source in config.sources if source.enabled and source.collection_reviewed
    ]
    conn.execute(
        "INSERT INTO reader_scan_health(monitoring_since) VALUES (%s) ON CONFLICT DO NOTHING",
        (now,),
    )
    monitoring_since, active = conn.execute(
        "SELECT monitoring_since,incident_started_at FROM reader_scan_health WHERE singleton FOR UPDATE"
    ).fetchone()
    if claim_daily_health_check(conn, config, now) is None:
        return False
    limits = config.reader_limits
    cutoff = now - timedelta(
        seconds=max(limits.stale_scan_seconds, 2 * limits.catchup_interval_seconds)
    )
    stalled = conn.execute(
        """SELECT s.last_success_at,s.last_error_code FROM unnest(%s::text[]) ids(source_id)
        LEFT JOIN telegram_source_state s USING (source_id)
        WHERE coalesce(s.last_success_at,%s) <= %s""",
        (sources, monitoring_since, cutoff),
    ).fetchall()
    if bool(stalled) == bool(active):
        return False
    conn.execute(
        "UPDATE reader_scan_health SET incident_started_at=%s WHERE singleton",
        (now if stalled else None,),
    )
    if not stalled:
        return False
    codes = {code for _, code in stalled if code and re.fullmatch(r"[a-z0-9_]{1,80}", code)}
    cooldown = conn.execute(
        "SELECT retry_at,wait_seconds,premium FROM reader_cooldown WHERE singleton AND retry_at > %s",
        (now,),
    ).fetchone()
    if stalled and cooldown:
        codes.add("flood_premium_wait" if cooldown[2] else "flood_wait")
    incident_id = uuid4()
    enqueue_event(
        conn,
        READER_SCAN_ROUTE,
        EventEnvelope(
            event_id=incident_id,
            schema_version=1,
            occurred_at=now,
            correlation_id=incident_id,
            payload=ReaderScanIncident(
                started_at=now,
                stalled_sources=len(stalled),
                total_sources=len(sources),
                oldest_scan_at=min((at for at, _ in stalled if at), default=None),
                retry_at=cooldown[0] if stalled and cooldown else None,
                wait_seconds=cooldown[1] if stalled and cooldown else None,
                codes=sorted(codes)[:20],
            ),
        ),
    )
    return True
