"""Owner status from the notification service's own durable state."""

from datetime import datetime
import re
from zoneinfo import ZoneInfo


def _code(value):
    return (
        value if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,80}", value) else "unknown"
    )


def render_status(conn, config, now):
    zone = ZoneInfo(config.timezone)

    def stamp(value):
        return value.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S %Z") if value else "not recorded"

    paused = conn.execute("SELECT paused FROM bot_control WHERE singleton").fetchone()[0]
    counts = dict(
        conn.execute("SELECT state,count(*) FROM outbound_parts GROUP BY state").fetchall()
    )
    jobs = dict(conn.execute("SELECT state,count(*) FROM jobs GROUP BY state").fetchall())
    poll = conn.execute(
        "SELECT last_success_at,last_error_code,next_retry_at,consecutive_failures FROM bot_poll_state WHERE singleton"
    ).fetchone()
    sender = conn.execute(
        "SELECT blocked_code,next_send_at FROM bot_send_state WHERE singleton"
    ).fetchone()
    last_delivery = conn.execute(
        "SELECT max(sent_at) FROM outbound_parts WHERE state='sent' AND operation!='delete'"
    ).fetchone()[0]
    from job_watcher.infrastructure.runtime_control import loaded_evidence

    evidence = loaded_evidence("telegram_bot")
    lines = ["Bot: running (owner command accepted)."]
    try:
        started = datetime.fromisoformat(evidence["started_at"])
        uptime = int((now - started).total_seconds())
        if uptime >= 0:
            lines.append(f"Uptime: {uptime // 3600}h {(uptime % 3600) // 60}m {uptime % 60}s.")
    except (KeyError, TypeError, ValueError):
        lines.append("Uptime: not recorded.")
    poll_state = "not recorded" if not poll or not poll[0] else "connected"
    if poll and poll[1]:
        poll_state = f"issue {_code(poll[1])}; consecutive failures: {poll[3]}"
    lines.append(f"Polling: {poll_state}.")
    lines.append("Last successful poll: " + stamp(poll[0] if poll else None) + ".")
    if poll and poll[2]:
        lines.append("Poll retry: " + stamp(poll[2]) + ".")
    lines.append(
        "Sending: "
        + ("blocked: " + _code(sender[0]) if sender and sender[0] else "not blocked")
        + "."
    )
    if sender and sender[1] > now:
        lines.append("Next send allowed: " + stamp(sender[1]) + ".")
    lines.append("Last confirmed delivery: " + stamp(last_delivery) + ".")
    lines.append(
        "Notifications: "
        + ("paused" if paused else ("enabled" if config.notifications_enabled else "disabled"))
        + "."
    )
    lines.append(
        f"Pending: {counts.get('pending', 0)}. Sending: {counts.get('sending', 0)}. "
        f"Uncertain: {counts.get('uncertain', 0)}. Failed: {counts.get('failed', 0)}."
    )
    lines.append(
        f"Jobs: pending {jobs.get('pending', 0)}, processing {jobs.get('processing', 0)}, "
        f"failed {jobs.get('failed', 0)}."
    )
    quiet = config.quiet_hours
    lines.append(
        "Quiet hours: "
        + (
            f"{quiet.start}–{quiet.end} {config.timezone}"
            if quiet and quiet.enabled
            else "disabled"
        )
        + "."
    )
    schedule = config.digest_schedule
    if schedule.enabled:
        saved = conn.execute(
            "SELECT schedule_version,next_run_at FROM digest_schedule_state WHERE singleton"
        ).fetchone()
        weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        lines.append(
            "Scheduled digests: "
            + ", ".join(weekdays[d - 1] for d in schedule.weekdays)
            + f" at {schedule.time} {config.timezone} (v{schedule.version})."
        )
        lines.append(
            "Next planned digest: "
            + (stamp(saved[1]) if saved and saved[0] == schedule.version else "awaiting scheduler")
            + "."
        )
    else:
        lines.append("Scheduled digests: disabled.")
    from .health_report import describe_schedule, next_planned_report

    if config.health_report.enabled:
        planned = next_planned_report(conn, config)
        lines.append(
            f"Health reports: {describe_schedule(config)}. Next: "
            + (stamp(planned) if planned else "awaiting scheduler")
            + "."
        )
    else:
        lines.append("Planned health reports: disabled; /health sends one now.")
    monitor = conn.execute(
        "SELECT enabled,last_error_code FROM monitor_sessions WHERE singleton"
    ).fetchone()
    lines.append("Live overview: " + ("on" if monitor and monitor[0] else "off") + ".")
    if monitor and monitor[1]:
        lines.append("Overview issue: " + _code(monitor[1]) + ".")
    return "\n".join(lines)
