"""Claim one local daily health-check slot in the calling service's schema."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from job_watcher.telegram_bot.policy import resolve_local


def claim_daily_health_check(conn, config, now):
    zone = ZoneInfo(config.timezone)
    day = now.astimezone(zone).date()
    due = resolve_local(
        datetime.combine(day, time.fromisoformat(config.health_report.time)), zone, end=False
    )
    if now < due:
        day -= timedelta(days=1)
    conn.execute("INSERT INTO daily_health_check DEFAULT VALUES ON CONFLICT DO NOTHING")
    checked_on, checked_at = conn.execute(
        "SELECT checked_on,checked_at FROM daily_health_check WHERE singleton FOR UPDATE"
    ).fetchone()
    if checked_on is None and now < due:
        return None
    if checked_on is not None and checked_on >= day:
        return None
    conn.execute(
        "UPDATE daily_health_check SET checked_on=%s,checked_at=%s WHERE singleton",
        (day, now),
    )
    return checked_at or now - timedelta(days=1)
