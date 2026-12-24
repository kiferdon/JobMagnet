"""Compact operator view of the existing service status snapshot."""

from datetime import datetime
from zoneinfo import ZoneInfo


def _time(value):
    return datetime.fromisoformat(value) if value else None


def _digest_summary(digests, now, zone):
    parts = []
    runs = digests.get("recent_runs", [])
    if runs:
        latest = runs[0]
        state = latest["state"]
        details = []
        if latest.get("failed_parts"):
            state = "partially sent" if latest.get("sent_parts") else "delivery failed"
            details.append(f"{latest['failed_parts']} failed")
        if latest.get("uncertain_parts"):
            if not latest.get("failed_parts"):
                state = "delivery unconfirmed"
            details.append(f"{latest['uncertain_parts']} unconfirmed")
        if state == "ready":
            state = "awaiting delivery"
        details.extend(latest.get("error_codes", []))
        parts.append(f"{_stamp(_time(latest['scheduled_at']), zone)} {state}")
        if details:
            parts[-1] += f" ({', '.join(details)})"
        if latest["state"] != "sent":
            last_sent = next((run for run in runs[1:] if run["state"] == "sent"), None)
            if last_sent:
                parts.append(f"last sent run {_stamp(_time(last_sent['scheduled_at']), zone)}")
    elif digests["enabled"]:
        parts.append("no runs recorded")

    next_run = _time(digests.get("next_run_at"))
    if not digests["enabled"]:
        parts.append("schedule disabled")
    elif next_run is None:
        parts.append("awaiting scheduler")
    else:
        label = "scheduler due since" if next_run <= now else "next"
        parts.append(f"{label} {_stamp(next_run, zone)}")
    return " | ".join(parts)


def _stamp(value, zone):
    return value.astimezone(zone).strftime("%b %d %H:%M %Z")


def _bot_summary(bot, now, zone):
    parts = []
    if bot.get("binding_conflict"):
        parts.append("destination binding conflict")
    elif bot.get("bound") is False:
        parts.append("destination unbound")
    if bot.get("paused"):
        parts.append("notifications paused")
    elif bot.get("notifications_enabled") is False:
        parts.append("notifications disabled")

    poll = bot.get("poller") or {}
    if poll.get("last_error_code"):
        parts.append(f"polling error {poll['last_error_code']}")
        if retry := _time(poll.get("next_retry_at")):
            parts[-1] += f" (retry {_stamp(retry, zone)})"
    elif last_poll := _time(poll.get("last_success_at")):
        parts.append(f"last poll {_stamp(last_poll, zone)}")

    if code := bot.get("send_blocked_code"):
        parts.append(f"sending blocked ({code})")
    elif (retry := _time(bot.get("next_send_at"))) and retry > now:
        parts.append(f"sending deferred until {_stamp(retry, zone)}")

    counts = bot.get("delivery_parts", {})
    pending = [
        f"{counts[state]} {state}"
        for state in ("pending", "sending", "uncertain")
        if counts.get(state)
    ]
    if pending:
        parts.append(f"delivery parts {', '.join(pending)}")
    if counts.get("failed"):
        parts.append(f"{counts['failed']} failed delivery parts on record")
    return " | ".join(parts) or "no delivery issues reported"


def format_status(snapshot, *, expected=()):
    now = _time(snapshot["checked_at"])
    services = {row["service"]: row for row in snapshot["services"]}
    running = 0
    issues = [f"{name} missing" for name in expected if name not in services]
    for name, service in services.items():
        state = service.get("state") or "unknown"
        if state != "running":
            issues.append(f"{name} {state}")
            continue
        running += 1
        if service.get("health") not in (None, "", "healthy"):
            issues.append(f"{name} {service['health']}")
        if service.get("status_error"):
            issues.append(f"{name} diagnostics unavailable")
    total = len(services) + sum(name not in services for name in expected)
    lines = [
        f"Services          {running}/{total} running" if total else "Services          none found"
    ]
    if issues:
        lines.append("Service issues    " + ", ".join(issues))

    bot = services.get("telegram-bot", {})
    digests = bot.get("digests")
    zone = ZoneInfo((digests or {}).get("timezone", "Asia/Yekaterinburg"))
    if bot.get("state") == "running" and not bot.get("status_error"):
        if digests:
            lines.append("Scheduled digest  " + _digest_summary(digests, now, zone))
        lines.append("Telegram bot      " + _bot_summary(bot, now, zone))

    reader = services.get("telegram-reader", {})
    if reader.get("reader_enabled") is False:
        lines.append("Telegram sources  reader disabled")
    elif "sources" in reader:
        sources = reader["sources"]
        attention = [source for source in sources if source.get("needs_attention")]
        trouble = attention or [source for source in sources if source.get("last_error_code")]
        summary = f"{len(trouble)}/{len(sources)}"
        if trouble:
            codes = sorted({s["last_error_code"] for s in trouble if s.get("last_error_code")})
            summary += " need attention" if attention else " reporting errors"
            if codes:
                summary += f" ({', '.join(codes)})"
        else:
            summary = f"{len(sources)} monitored, no errors reported"
        lines.append("Telegram sources  " + summary)
        if started := _time(reader.get("scan_incident_started_at")):
            lines.append("Telegram incident detected " + _stamp(started, zone))
        if cooldown := reader.get("reader_cooldown"):
            label = "premium flood wait" if cooldown["premium"] else "flood wait"
            retry = _stamp(_time(cooldown["retry_at"]), zone)
            lines.append(
                f"Telegram retry    {retry} ({label}, {cooldown['wait_seconds']}s requested)"
            )

    for name, service in services.items():
        if name == "web-reader" and "failed_jobs" in service:
            recent = service.get("work_last_7_days")
            if recent is None:
                work = ["7-day work counts unavailable"]
            else:
                work = [
                    f"{recent['failed_jobs']} failed jobs",
                    f"{recent['unfinished_jobs']} unfinished jobs",
                ]
                if recent["pending_outbox"]:
                    work.append(f"{recent['pending_outbox']} unpublished events")
            label = "web-reader (7d)"
        else:
            label = name
            work = [
                f"{count} {description}"
                for key, description in (
                    ("failed_jobs", "failed jobs on record"),
                    ("unfinished_jobs", "unfinished jobs"),
                    ("pending_outbox", "unpublished events"),
                )
                if (count := service.get(key))
            ]
        detail = service.get("codex") or service.get("hirify") or {}
        if blocked := detail.get("input_budget_blocked"):
            count = detail.get("largest_blocked_input_characters")
            largest = f" ({count:,} characters for the largest)" if count else ""
            work.append(f"{blocked} Codex jobs held by input budget{largest}")
        if code := detail.get("blocked_code") or detail.get("last_error_code"):
            work.append(code)
        if work:
            lines.append(f"{label:<18}" + ", ".join(work))
    return "\n".join(lines)
