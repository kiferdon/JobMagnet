"""Owner-requested overview rendering and one fenced external edit."""

from decimal import Decimal
from datetime import datetime
from zoneinfo import ZoneInfo

from job_watcher.infrastructure.database import transaction
from job_watcher.infrastructure.jobs import LeaseLost
from .api import BotApiError
from job_watcher.domain.routing import best_result, route_results


def render_overview(conn, config, *, live=False):
    from .delivery_repository import approved_profile_versions

    from .search_settings import routing_weights

    approved = approved_profile_versions(config)
    weights = routing_weights(conn, config)
    total = conn.execute("SELECT count(*) FROM evaluation_heads").fetchone()[0]
    rows = conn.execute("""SELECT e.payload FROM evaluation_heads h JOIN evaluations e USING(vacancy_id,vacancy_version)
                         ORDER BY e.payload->>'discovered_at' DESC,h.vacancy_id LIMIT 10""").fetchall()
    lines = [
        "Live vacancy overview" if live else "Vacancy overview",
        f"Latest {len(rows)} of {total} · all categories",
        "",
    ]

    def compact(value, limit):
        return " ".join(str(value or "").split())[:limit]

    for index, (payload,) in enumerate(rows, 1):
        results = payload.get("profile_results", [])
        best = (
            best_result(results, approved, thresholds=config.match_thresholds, weights=weights)
            or {}
            if config.match_thresholds is not None
            # Rejected results keep their fit score, so they rank after any other.
            else max(
                results,
                key=lambda r: (r.get("category") != "rejected", Decimal(r.get("score", "-1"))),
                default={},
            )
        )
        facts = payload.get("facts", {})
        score = best.get("score", "—")
        coverage = best.get("coverage")
        label = best.get("category", "unassessed")
        if config.match_thresholds is not None:
            label = route_results(results, config.match_thresholds, approved, weights)
            if label == "pending":
                score = "—"
        if best and approved.get(best.get("profile_id")) != best.get("profile_version"):
            label += f" · profile v{best.get('profile_version')}"
        title = compact(facts.get("role") or "Unclassified message", 85)
        company = compact(facts.get("company"), 40)
        entry = f"{index}. {score} · {title}" + (" — " + company if company else "")
        evidence = (
            f"{round(Decimal(coverage) * 100)}% known" if coverage is not None else "score pending"
        )
        flags = f" · {len(best.get('violated', []))} blocker(s)" if best.get("violated") else ""
        lines += [entry, f"   {label} · {evidence}{flags}"]
        link = payload.get("application_url") or next(
            iter(payload.get("publication_urls", [])), None
        )
        if (
            link
            and len(link) < 300
            and len(("\n".join(lines) + "\n" + link).encode("utf-16-le")) // 2
            + (len(rows) - index) * 350
            + 250
            <= 4000
        ):
            lines.append(link)
        lines.append("")
    lines += [
        "Scores select delivery; blockers and unknowns remain visible."
        if config.match_thresholds
        else "Fit is separate from blockers. Unknown information reduces coverage.",
        "/cancel stops updates." if live else "/monitor starts live updates.",
    ]
    if live and config.quiet_hours and config.quiet_hours.enabled:
        lines.append(
            "Automatic updates pause "
            + config.quiet_hours.start
            + "–"
            + config.quiet_hours.end
            + " "
            + config.timezone
            + ". /overview refreshes now."
        )
    evaluated = [payload.get("evaluated_at") for (payload,) in rows if payload.get("evaluated_at")]
    if evaluated:
        latest = max(datetime.fromisoformat(value) for value in evaluated).astimezone(
            ZoneInfo(config.timezone)
        )
        lines.append("Latest evaluation: " + latest.strftime("%d %b %H:%M") + " " + config.timezone)
    body = "\n".join(lines)
    # Full source bodies are on the dashboard, not copied into overview cards.
    if len(body.encode("utf-16-le")) // 2 > 4000:
        from .rendering import split_notification

        body = split_notification(body, 3900)[0] + "\nOpen the dashboard for the full list."
    return body


def send_monitor_once(settings, client, clock, *, on_outcome=None):
    from .delivery import sender_lock
    from .monitor_repository import claim_edit, finish_edit, claim_current

    with sender_lock(settings) as acquired:
        if not acquired:
            return False
        with transaction(settings.database) as conn:
            claim = claim_edit(conn, clock(), settings.config)
        if claim is None:
            return False
        error = None
        try:
            if client.get_me().id != settings.config.notification_bot_id:
                raise BotApiError("bot_identity_mismatch", "permanent")
            with transaction(settings.database) as conn:
                if not claim_current(conn, claim, clock()):
                    return True
            client.edit_message(claim.message_id, settings.config.destination_chat_id, claim.body)
        except BotApiError as failure:
            error = failure
        except ValueError:
            error = BotApiError("invalid_outbound", "permanent")
        try:
            with transaction(settings.database) as conn:
                finish_edit(conn, claim, clock(), settings.config, error)
        except LeaseLost:
            return True
        if on_outcome is not None:
            on_outcome(error)
        return True
