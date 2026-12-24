"""Validate immutable inputs and preserve invalid inputs without logging them."""

from hashlib import sha256
from uuid import uuid4

from job_watcher.contracts.events import MAX_EVENT_BYTES, decode_event, encode_event

MAX_BODY_BYTES = MAX_EVENT_BYTES
INPUT_ROUTES = {
    "application_writer": {
        "vacancy.processing.changed",
        "custom.description.resolved",
        "vacancy.content.ready",
        "vacancy.application-context.ready",
        "application.draft.requested",
        "owner.preference.changed",
    },
    "matcher": {
        "vacancy.description.resolved",
        "publication.observed",
        "vacancy.content.ready",
        "vacancy.match-feedback.recorded",
        "owner.preference.changed",
        "owner.search-settings.changed",
        "health.report.requested",
    },
    "telegram_bot": {
        "vacancy.processing.changed",
        "custom.description.resolved",
        "vacancy.feedback.interpreted",
        "owner.preference.applied",
        "vacancy.application-link.resolved",
        "vacancy.evaluated",
        "vacancy.application-context.ready",
        "application.templates.ready",
        "application.draft.progress",
        "application.draft.completed",
        "application.draft.failed",
        "health.report.computed",
        "incident.telegram-scans.changed",
    },
    "web_reader": {
        "vacancy.description.requested",
        "custom.description.requested",
        "publication.enrichment.requested",
        "hirify.webhook",
        "vacancy.application-link.requested",
    },
    "telegram_reader": {"publication.enriched", "telegram.reference.requested"},
}


def quarantine(conn, routing_key: str, body: bytes, reason: str) -> None:
    conn.execute(
        """INSERT INTO quarantine (id, message_hash, routing_key, reason, raw_body)
        VALUES (%s,%s,%s,%s,%s)""",
        (uuid4(), sha256(body).hexdigest(), routing_key[:200], reason, body[:MAX_BODY_BYTES]),
    )


def persist_input(conn, service: str, routing_key: str, body: bytes) -> None:
    if len(body) > MAX_BODY_BYTES:
        quarantine(conn, routing_key, body, "body_too_large")
        return
    allowed = INPUT_ROUTES.get(service)
    if routing_key not in ({allowed} if isinstance(allowed, str) else allowed or set()):
        quarantine(conn, routing_key, body, "unsupported_route")
        return
    try:
        event = decode_event(body, routing_key)
    except ValueError:
        quarantine(conn, routing_key, body, "invalid_event")
        return
    canonical = encode_event(event)
    inserted = conn.execute(
        """INSERT INTO jobs (event_id, routing_key, body) VALUES (%s,%s,%s)
        ON CONFLICT (event_id) DO NOTHING RETURNING event_id""",
        (event.event_id, routing_key, canonical),
    ).fetchone()
    if inserted is None:
        stored = conn.execute(
            "SELECT routing_key, body FROM jobs WHERE event_id=%s", (event.event_id,)
        ).fetchone()
        if stored[0] != routing_key or bytes(stored[1]) != canonical:
            quarantine(conn, routing_key, body, "conflicting_event_id")
            return
    if service == "matcher":
        from job_watcher.matcher.feed import capture_receipt

        capture_receipt(conn, event)
