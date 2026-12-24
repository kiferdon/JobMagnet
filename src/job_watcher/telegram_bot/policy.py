"""Timezone-aware alert windows, independent of send retries and bot commands."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from job_watcher.config_live import QuietHours
from job_watcher.contracts.base import WireModel, utc_timestamp


# Longest wait honoured from a Telegram retry_after; longer server hints are clamped.
MAX_SERVER_WAIT_SECONDS = 3600


def wait_is_stale(until, now, longest_seconds):
    """A dual-boot host can boot with its clock hours ahead until NTP corrects it.

    A stored gate beyond any delay this code can set was written under that skew; honouring
    it would silence the bot for hours, so callers treat it as already due.
    """
    return until > now + timedelta(seconds=longest_seconds + MAX_SERVER_WAIT_SECONDS)


class NotificationPolicy(WireModel):
    timezone: str
    quiet_hours: QuietHours | None = None
    enabled: bool = True
    paused: bool = False


def resolve_local(naive, zone, *, end):
    # Gaps move to the first valid minute. Folds cover the whole repeated window.
    for minute in range(1441):
        candidate = naive + timedelta(minutes=minute)
        instants = set()
        for fold in (0, 1):
            utc = candidate.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if utc.astimezone(zone).replace(tzinfo=None) == candidate:
                instants.add(utc)
        if instants:
            return max(instants) if end else min(instants)
    raise ValueError("timezone discontinuity exceeds one day")


def next_allowed_send(now, policy):
    now = utc_timestamp(now)
    if not policy.enabled or policy.paused:
        return None
    quiet = policy.quiet_hours
    if quiet is None or not quiet.enabled:
        return now
    zone = ZoneInfo(policy.timezone)
    local = now.astimezone(zone)
    start = datetime.strptime(quiet.start, "%H:%M").time()
    finish = datetime.strptime(quiet.end, "%H:%M").time()
    for delta in (-1, 0, 1):
        day = local.date() + timedelta(days=delta)
        start_local = datetime.combine(day, start)
        end_local = datetime.combine(day + timedelta(days=finish < start), finish)
        begin = resolve_local(start_local, zone, end=False)
        end = resolve_local(end_local, zone, end=True)
        if begin <= now < end:
            return end
    return now
