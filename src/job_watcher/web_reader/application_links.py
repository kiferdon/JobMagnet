"""Cached contact reveals, scoped to explicit owner/strong-match requests."""

from urllib.parse import urlsplit
from job_watcher.contracts.company import public_web_url


def reveal_destination(data):
    contacts = data.get("contacts") or []
    values = {
        value
        for contact in contacts
        if isinstance(contact, dict)
        and contact.get("type") == "url"
        and (value := public_web_url(contact.get("value")))
        and urlsplit(value).hostname not in {"hirify.me", "www.hirify.me"}
    }
    if values:
        return next(iter(values)) if len(values) == 1 else None
    candidates = set()
    for key in ("source_url", "original_url", "application_url", "apply_url", "url"):
        value = public_web_url(data.get(key))
        if value and urlsplit(value).hostname not in {"hirify.me", "www.hirify.me"}:
            candidates.add(value)
    return next(iter(candidates)) if len(candidates) == 1 else None


def resolve_request(conn, request, config, client, now, *, attempt=1):
    from datetime import timedelta
    from psycopg.types.json import Jsonb
    from job_watcher.contracts.application_links import ApplicationLinkResolved
    from .hirify_normalization import hirify_job_id
    from .hirify_api import HirifyError

    if request.owner_id != config.owner_id:
        raise ValueError("application_link_owner_mismatch")
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('hirify-application-links'))")
    ident = hirify_job_id(request.canonical_url)
    cached = conn.execute(
        "SELECT payload,checked_at FROM application_destinations WHERE vacancy_id=%s", (ident,)
    ).fetchone()
    if cached and now - cached[1] < timedelta(days=1):
        return ApplicationLinkResolved(**request.model_dump(), **cached[0])
    result = {"status": "uncertain", "error_code": "reveal_confirmation_unknown"}
    if attempt <= 1:
        try:
            account = client.request("GET", "/me")
            if "agent:reveal" not in account.get("abilities", []):
                result = {"status": "access", "error_code": "hirify_missing_reveal_ability"}
            elif account.get("quota", {}).get("reveal", {}).get("remaining", 0) < 1:
                result = {"status": "quota", "error_code": "hirify_reveal_quota"}
            else:
                data = client.reveal_vacancy(ident)
                url = reveal_destination(data)
                contacts = data.get("contacts") or []
                emails = [
                    c["value"]
                    for c in contacts
                    if isinstance(c, dict)
                    and c.get("type") == "email"
                    and isinstance(c.get("value"), str)
                ]
                contact = "\n".join(emails)[:1500] or None
                result = {
                    "status": "resolved" if url or contact else "unavailable",
                    "destination_url": url,
                    "contact_text": contact,
                }
        except HirifyError as error:
            result = {
                "status": "uncertain"
                if error.status == 0
                else "quota"
                if error.status == 429
                else "access"
                if error.status in {401, 403, 409}
                else "unavailable",
                "error_code": error.code,
            }
    conn.execute(
        "INSERT INTO application_destinations VALUES(%s,%s,%s) ON CONFLICT(vacancy_id) DO UPDATE SET payload=EXCLUDED.payload,checked_at=EXCLUDED.checked_at",
        (ident, Jsonb(result), now),
    )
    return ApplicationLinkResolved(**request.model_dump(), **result)


def handle_request(processor, conn, event):
    from datetime import datetime, UTC
    from uuid import uuid4
    from job_watcher.contracts.events import EventEnvelope
    from job_watcher.infrastructure.outbox import enqueue_event

    row = conn.execute(
        "SELECT attempt_count FROM jobs WHERE event_id=%s", (event.event_id,)
    ).fetchone()
    result = resolve_request(
        conn,
        event.payload,
        processor.config,
        processor.client,
        datetime.now(UTC),
        attempt=row[0] if row else 1,
    )
    enqueue_event(
        conn,
        "vacancy.application-link.resolved",
        EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=datetime.now(UTC),
            correlation_id=event.payload.request_id,
            payload=result,
        ),
    )
