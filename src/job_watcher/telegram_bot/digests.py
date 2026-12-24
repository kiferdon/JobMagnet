"""Bot-owned scheduled snapshots, durable reservations and manual previews."""

from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from job_watcher.contracts.live import EvaluationV2
from job_watcher.contracts.scored import EvaluationV3
from job_watcher.contracts.semantic import (
    EvaluationV4,
    EvaluationV5,
    EvaluationV6,
    EvaluationV7,
    EvaluationV8,
)
from job_watcher.domain.routing import best_result, route_results
from .delivery_repository import approved_profile_versions
from .policy import resolve_local
from .rendering import render_live_notification
from .rich_text import utf16_size


EVALUATION = TypeAdapter(
    EvaluationV8
    | EvaluationV7
    | EvaluationV6
    | EvaluationV5
    | EvaluationV4
    | EvaluationV3
    | EvaluationV2
)


def next_digest_at(schedule, timezone, after):
    zone = ZoneInfo(timezone)
    local = after.astimezone(zone)
    time = datetime.strptime(schedule.time, "%H:%M").time()
    for offset in range(8):
        day = local.date() + timedelta(days=offset)
        if day.isoweekday() in schedule.weekdays:
            instant = resolve_local(datetime.combine(day, time), zone, end=False)
            if instant > after:
                return instant
    raise ValueError("no next digest time")


def _fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def policy_fingerprint(config):
    return _fingerprint(
        dict(
            profiles=approved_profile_versions(config),
            thresholds=config.match_thresholds.model_dump(mode="json")
            if config.match_thresholds
            else None,
            include_hard_matches=config.digest_schedule.include_hard_matches,
        )
    )


def digest_candidates(conn, config):
    if config.match_thresholds is None:
        return []
    from .search_settings import routing_weights

    approved = approved_profile_versions(config)
    weights = routing_weights(conn, config)
    rows = conn.execute("""SELECT e.payload FROM evaluation_heads h
        JOIN evaluations e USING(vacancy_id,vacancy_version)
        WHERE processing_current(e.payload)
        AND NOT EXISTS(SELECT 1 FROM digest_members m WHERE m.vacancy_id=h.vacancy_id)""").fetchall()
    allowed = (
        {"potential", "chosen"} if config.digest_schedule.include_hard_matches else {"potential"}
    )
    from .owner_preferences import preferences_current

    candidates = [
        payload
        for (payload,) in rows
        if preferences_current(conn, payload, config)
        and route_results(
            payload.get("profile_results", []), config.match_thresholds, approved, weights
        )
        in allowed
    ]
    candidates.sort(
        key=lambda p: (
            -Decimal(
                str(
                    best_result(
                        p["profile_results"],
                        approved,
                        thresholds=config.match_thresholds,
                        weights=weights,
                    )["score"]
                )
            ),
            p["discovered_at"],
            p["vacancy_id"],
        )
    )
    return candidates[: config.digest_schedule.max_entries]


def render_digest(candidates, config, *, manual=False, weights=None, title=None, empty=None):
    from html import escape

    heading = escape(title) if title else "Vacancy digest preview" if manual else "Vacancy digest"
    lines = [
        f"📬 <b>{heading}</b>",
        f"{len(candidates)} matching {'vacancy' if len(candidates) == 1 else 'vacancies'}",
    ]
    for payload in candidates:
        evaluation = EVALUATION.validate_json(json.dumps(payload))
        lines.extend(
            [
                "",
                render_live_notification(
                    evaluation, config.timezone, config.match_thresholds, weights
                ),
            ]
        )
    if not candidates:
        lines.extend(["", empty or "No matching vacancies since the previous planned digest."])
    if manual:
        lines.extend(
            ["", "<i>Preview only; the planned digest and its delivery state are unchanged.</i>"]
        )
    body = "\n".join(lines)
    budget = config.delivery_limits.max_utf16_units - 64
    # Preserve the original link in the immutable snapshot. Telegram cannot send
    # an atomic anchor larger than a part; allow for a company's bold wrapper.
    return re.sub(
        r'<a href="[^"]*">.*?</a>',
        lambda match: (
            match.group()
            if utf16_size(match.group()) <= budget - 7
            else match.group().split(">", 1)[1][:-4]
            + " [Link exceeds the message limit; open this vacancy in the dashboard.]"
        ),
        body,
        flags=re.S,
    )


def render_manual_digest(conn, config):
    if config.match_thresholds is None:
        return "Score-based digests are not configured."
    from .search_settings import routing_weights

    return render_digest(
        digest_candidates(conn, config),
        config,
        manual=True,
        weights=routing_weights(conn, config),
    )


def reconcile_digests(conn, config):
    """Release unattempted stale reservations; preserve every started snapshot."""
    fingerprint = policy_fingerprint(config)
    stale = conn.execute(
        """SELECT run_id FROM digest_runs r WHERE state='ready'
        AND policy_fingerprint!=%s AND NOT EXISTS(SELECT 1 FROM outbound_parts p
            JOIN outbound_attempts a USING(part_id) WHERE p.digest_run_id=r.run_id)
        FOR UPDATE""",
        (fingerprint,),
    ).fetchall()
    for (run_id,) in stale:
        conn.execute("UPDATE digest_runs SET state='superseded' WHERE run_id=%s", (run_id,))
        conn.execute(
            "UPDATE outbound_parts SET state='superseded',last_error_code='stale_profile_policy' WHERE digest_run_id=%s AND state='pending'",
            (run_id,),
        )
        conn.execute("DELETE FROM digest_members WHERE run_id=%s", (run_id,))


def plan_due_digest(conn, config, now):
    from job_watcher.infrastructure.runtime_control import draining

    if draining(conn):
        return None
    schedule = config.digest_schedule
    # Serializes schedule/version changes with digest claims and reservations.
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('job_watcher_digest_scheduler'))")
    reconcile_digests(conn, config)
    if not schedule.enabled or not config.notifications_enabled:
        return None
    control = conn.execute("SELECT paused FROM bot_control WHERE singleton").fetchone()
    if control and control[0]:
        return None
    fingerprint = _fingerprint(
        dict(schedule=schedule.model_dump(mode="json"), timezone=config.timezone)
    )
    state = conn.execute(
        "SELECT schedule_version,fingerprint,next_run_at FROM digest_schedule_state WHERE singleton FOR UPDATE"
    ).fetchone()
    if state is None or state[1] != fingerprint:
        if state and schedule.version <= state[0]:
            raise ValueError("changed digest schedule requires a newer version")
        next_run = next_digest_at(schedule, config.timezone, now - timedelta(microseconds=1))
        conn.execute(
            """INSERT INTO digest_schedule_state VALUES(true,%s,%s,%s)
            ON CONFLICT(singleton) DO UPDATE SET schedule_version=EXCLUDED.schedule_version,
            fingerprint=EXCLUDED.fingerprint,next_run_at=EXCLUDED.next_run_at""",
            (schedule.version, fingerprint, next_run),
        )
        due = next_run
    else:
        due = state[2]
    if due > now:
        return None
    next_run = next_digest_at(schedule, config.timezone, now)
    conn.execute("UPDATE digest_schedule_state SET next_run_at=%s WHERE singleton", (next_run,))
    if schedule.missed_runs == "next_scheduled" and due < now - timedelta(minutes=1):
        return None
    candidates = digest_candidates(conn, config)
    if not candidates and not schedule.send_empty:
        return None
    run_id = uuid4()
    from .search_settings import routing_weights

    payload = dict(
        profiles=approved_profile_versions(config),
        members=candidates,
        weights={k: str(v) for k, v in routing_weights(conn, config).items()},
    )
    conn.execute(
        """INSERT INTO digest_runs(run_id,owner_id,schedule_version,scheduled_at,created_at,policy_fingerprint,payload)
        VALUES(%s,%s,%s,%s,%s,%s,%s)""",
        (
            run_id,
            config.owner_id,
            schedule.version,
            due,
            now,
            policy_fingerprint(config),
            Jsonb(payload),
        ),
    )
    for member in candidates:
        conn.execute(
            "INSERT INTO digest_members VALUES(%s,%s,%s)",
            (member["vacancy_id"], member["vacancy_version"], run_id),
        )
    from .preparation_repository import plan_selector_parts

    plan_selector_parts(conn, payload, config, now, run_id=run_id)
    return run_id
