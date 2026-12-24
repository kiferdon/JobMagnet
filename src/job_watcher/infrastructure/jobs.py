"""Durable attempts with bounded retries and transactional fencing."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from psycopg import Connection

from job_watcher.config import RetrySettings, ServiceSettings
from job_watcher.contracts.base import utc_timestamp
from job_watcher.contracts.events import EventEnvelope, FailurePayload, ParsedEvent, decode_event

from .database import transaction
from .outbox import enqueue_event

JobHandler = Callable[[Connection, ParsedEvent], None]


class LeaseLost(RuntimeError):
    pass


class JobFailure(RuntimeError):
    """A handler's safe machine code and explicit retry policy."""

    def __init__(self, code, *, retry_after=0, reset_at=None, terminal=False, defer=False):
        import re

        if not re.fullmatch(r"[a-z][a-z0-9_]{0,99}", code):
            raise ValueError("invalid job error code")
        super().__init__(code)
        self.code, self.retry_after, self.reset_at = code, retry_after, reset_at
        self.terminal, self.defer = terminal, defer


@dataclass(frozen=True)
class JobClaim:
    event_id: UUID
    routing_key: str
    body: bytes
    token: UUID
    attempt: int


def failure_outcome(attempt: int, now: datetime, retry: RetrySettings):
    if attempt >= retry.max_attempts:
        return "failed", None
    return "pending", utc_timestamp(now) + timedelta(seconds=retry.delays_seconds[attempt - 1])


def assert_lease(current_token, expires_at, expected_token, now):
    if current_token != expected_token or expires_at is None or expires_at <= utc_timestamp(now):
        raise LeaseLost("job lease lost")


def publish_job_failure(conn, service, original, attempts, now, error_code):
    enqueue_event(
        conn,
        "processing.failed",
        EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=now,
            correlation_id=original.correlation_id,
            payload=FailurePayload(
                service=service,
                failed_event_id=original.event_id,
                attempts=attempts,
                error_code=error_code,
            ),
        ),
    )


def _failure_event(conn, settings, body, route, attempts, now, error_code):
    original = decode_event(bytes(body), route)
    publish_job_failure(conn, settings.service, original, attempts, now, error_code)


def claim_job(conn, settings: ServiceSettings, now: datetime) -> JobClaim | None:
    from job_watcher.infrastructure.runtime_control import draining

    if draining(conn):
        return None
    now = utc_timestamp(now)
    row = conn.execute(
        """SELECT event_id, routing_key, body, attempt_count FROM jobs
        WHERE (state='pending' AND next_attempt_at <= %s)
           OR (state='processing' AND lease_expires_at <= %s)
        ORDER BY next_attempt_at, event_id FOR UPDATE SKIP LOCKED LIMIT 1""",
        (now, now),
    ).fetchone()
    if row is None:
        return None
    event_id, route, body, attempts = row
    if attempts >= settings.config.retry.max_attempts:
        conn.execute(
            """UPDATE jobs SET state='failed', last_error_code='lease_expired',
            lease_token=NULL, lease_expires_at=NULL WHERE event_id=%s""",
            (event_id,),
        )
        _failure_event(conn, settings, body, route, attempts, now, "lease_expired")
        return None
    token = uuid4()
    conn.execute(
        """UPDATE jobs SET state='processing', attempt_count=attempt_count+1,
        lease_token=%s, lease_expires_at=%s WHERE event_id=%s""",
        (token, now + timedelta(seconds=settings.config.lease_seconds), event_id),
    )
    return JobClaim(event_id, route, bytes(body), token, attempts + 1)


def complete_job(conn, claim: JobClaim, now: datetime) -> None:
    row = conn.execute(
        "SELECT lease_token, lease_expires_at FROM jobs WHERE event_id=%s FOR UPDATE",
        (claim.event_id,),
    ).fetchone()
    assert_lease(row[0], row[1], claim.token, now)
    conn.execute(
        """UPDATE jobs SET state='completed', lease_token=NULL, lease_expires_at=NULL,
        last_error_code=NULL WHERE event_id=%s""",
        (claim.event_id,),
    )


def fail_job(conn, settings, claim: JobClaim, now: datetime, error=None):
    row = conn.execute(
        "SELECT lease_token FROM jobs WHERE event_id=%s FOR UPDATE", (claim.event_id,)
    ).fetchone()
    if row[0] != claim.token:
        return False
    state, next_at = failure_outcome(claim.attempt, now, settings.config.retry)
    code, undo_attempt = "handler_error", False
    if isinstance(error, JobFailure):
        code = error.code
        if error.terminal:
            state, next_at = "failed", None
        elif error.defer or error.retry_after or error.reset_at:
            state = "pending" if error.defer else state
            undo_attempt = error.defer
            next_at = max(
                next_at or now, now + timedelta(seconds=error.retry_after), error.reset_at or now
            )
    conn.execute(
        """UPDATE jobs SET state=%s, next_attempt_at=COALESCE(%s,next_attempt_at),
        last_error_code=%s, attempt_count=attempt_count-%s,
        lease_token=NULL, lease_expires_at=NULL WHERE event_id=%s""",
        (state, next_at, code, int(undo_attempt), claim.event_id),
    )
    if state == "failed":
        _failure_event(
            conn,
            settings,
            claim.body,
            claim.routing_key,
            claim.attempt,
            now,
            code,
        )
    return True


def run_job_once(settings: ServiceSettings, handler: JobHandler, clock, *, on_failure=None) -> bool:
    with transaction(settings.database) as conn:
        claim = claim_job(conn, settings, clock())
    if claim is None:
        return False
    try:
        with transaction(settings.database) as conn:
            handler(conn, decode_event(claim.body, claim.routing_key))
            complete_job(conn, claim, clock())
    except LeaseLost:
        # The entire business transaction has rolled back; the new owner decides the result.
        return True
    except Exception as error:
        with transaction(settings.database) as conn:
            now = utc_timestamp(clock())
            if fail_job(conn, settings, claim, now, error) and on_failure is not None:
                on_failure(conn, error, now)
    return True


def replay_failed(conn, event_id: UUID, now: datetime) -> bool:
    return (
        conn.execute(
            """UPDATE jobs SET state='pending', attempt_count=0, next_attempt_at=%s,
        lease_token=NULL, lease_expires_at=NULL, last_error_code=NULL
        WHERE event_id=%s AND state='failed'""",
            (utc_timestamp(now), event_id),
        ).rowcount
        == 1
    )
