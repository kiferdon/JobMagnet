"""Caller-owned enqueue transactions and fenced, leased publication."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from job_watcher.config import ServiceSettings
from job_watcher.contracts.base import utc_timestamp
from job_watcher.contracts.events import ParsedEvent, encode_event

from .database import transaction


@dataclass(frozen=True)
class OutboxClaim:
    event_id: UUID
    routing_key: str
    body: bytes
    token: UUID


def enqueue_event(conn, routing_key: str, event: ParsedEvent) -> None:
    conn.execute(
        "INSERT INTO outbox (event_id, routing_key, body) VALUES (%s,%s,%s)",
        (event.event_id, routing_key, encode_event(event)),
    )


def claim_outbox(conn, now: datetime, lease_seconds: int) -> OutboxClaim | None:
    now = utc_timestamp(now)
    row = conn.execute(
        """SELECT event_id, routing_key, body FROM outbox
        WHERE published_at IS NULL AND (lease_expires_at IS NULL OR lease_expires_at <= %s)
        ORDER BY created_at, event_id FOR UPDATE SKIP LOCKED LIMIT 1""",
        (now,),
    ).fetchone()
    if row is None:
        return None
    token = uuid4()
    conn.execute(
        "UPDATE outbox SET lease_token=%s, lease_expires_at=%s WHERE event_id=%s",
        (token, now + timedelta(seconds=lease_seconds), row[0]),
    )
    return OutboxClaim(row[0], row[1], bytes(row[2]), token)


def publish_claim(claim: OutboxClaim, publisher) -> None:
    publisher.publish(claim.routing_key, claim.body, claim.event_id)


def confirm_claim(conn, claim: OutboxClaim, now: datetime) -> bool:
    return (
        conn.execute(
            """UPDATE outbox SET published_at=%s, lease_token=NULL, lease_expires_at=NULL
        WHERE event_id=%s AND lease_token=%s AND published_at IS NULL""",
            (utc_timestamp(now), claim.event_id, claim.token),
        ).rowcount
        == 1
    )


def relay_once(settings: ServiceSettings, publisher, now: datetime) -> int:
    with transaction(settings.database) as conn:
        claim = claim_outbox(conn, now, settings.config.lease_seconds)
    if claim is None:
        return 0
    publish_claim(claim, publisher)
    with transaction(settings.database) as conn:
        return int(confirm_claim(conn, claim, now))
