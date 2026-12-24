"""Durable, single-slot rendering of explicit ``render_required`` shells.

The web-reader worker owns the queue (``render_jobs``), the global lease, retries,
host scheduling, extraction and provenance. The render gateway is called outside
any database transaction, and its result is applied only while the lease that
started it is still held. Only a ``rendered`` result can produce content; it then
passes the unchanged ``extract_job_page`` and must be exactly one job with the
requested identity. DOM, page text and the control secret are never logged.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import http.client
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

from psycopg.types.json import Jsonb
from pydantic import ValidationError

from job_watcher.contracts.base import utc_timestamp
from job_watcher.contracts.content import DescriptionRequestV2, VacancyContent
from job_watcher.contracts.events import decode_event, encode_event
from job_watcher.contracts.rendering import (
    RenderCounters,
    RenderHealthV1,
    RenderRequestV1,
    RenderResultV1,
    RequestBudgets,
)
from job_watcher.domain.job_links import canonical_job_link
from job_watcher.infrastructure.database import transaction
from .job_pages import PageError, extract_job_page

REQUEST_ROUTES = ("vacancy.description.requested", "custom.description.requested")
# Gateway outcomes a later bounded attempt may resolve; everything else is final.
TRANSIENT = frozenset(
    {
        "renderer_unavailable",
        "render_busy",
        "renderer_timeout",
        "renderer_crashed",
        "renderer_cancelled",
    }
)
FINAL_CODES = {
    "render_incomplete": "render_incomplete",
    "render_failed": "render_failed",
    "dom_too_large": "render_dom_too_large",
    "renderer_timeout": "renderer_timeout",
    "renderer_crashed": "renderer_crashed",
    "renderer_cancelled": "renderer_cancelled",
    "renderer_unavailable": "renderer_unavailable",
    "render_busy": "renderer_unavailable",
}
RETRY_DELAYS = (30, 120)
BUSY_DELAY = 5
# Gateway pickup wait (a fresh renderer container may be starting) plus margin.
PICKUP_ALLOWANCE = 20
LEASE_MARGIN = 90


def _utcnow():
    return datetime.now(UTC)


def attempt_request_id(render_id, attempt):
    """The gateway idempotency key of one attempt of one durable render.

    A replayed HTTP call within an attempt reuses it (the gateway answers from its
    last result), while every new attempt gets a new key and therefore a real,
    fresh render instead of a cached transient failure.
    """
    return uuid5(render_id, f"render-attempt-{int(attempt)}")


def _host(url):
    return (urlsplit(url).hostname or "").lower().rstrip(".")


def _unavailable(request_id, now):
    return RenderResultV1(
        request_id=request_id,
        status="renderer_unavailable",
        counters=RenderCounters(requests=0, wire_bytes=0, decoded_bytes=0, denied=0, outbound=0),
        started_at=now,
        finished_at=now,
    )


class RenderClient:
    """Worker side of the control interface (render-control network, bearer secret)."""

    def __init__(self, settings, clock=_utcnow):
        self.settings = settings
        self.clock = clock

    def _secret(self):
        try:
            secret = self.settings.secret_file.read_bytes().strip()
        except (OSError, AttributeError):
            return None
        return secret if len(secret) >= 32 else None

    def _call(self, method, path, body=None, timeout=10.0):
        secret = self._secret()
        if secret is None:
            raise OSError("render control secret unavailable")
        parts = urlsplit(self.settings.gateway_url)
        connection = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=timeout)
        try:
            headers = {"Authorization": "Bearer " + secret.decode("latin-1")}
            if body is not None:
                headers["Content-Type"] = "application/json"
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read(16 * 1024 * 1024 + 1)
            if response.status != 200 or len(data) > 16 * 1024 * 1024:
                raise OSError("render gateway refused the request")
            return data
        finally:
            connection.close()

    def health(self):
        try:
            return RenderHealthV1.model_validate_json(self._call("GET", "/v1/health"))
        except (OSError, http.client.HTTPException, ValidationError):
            return None

    def render(self, request):
        """Preflight, then one synchronous render. Never raises; failures are named."""
        health = self.health()
        if health is None or not health.ready:
            return _unavailable(request.request_id, utc_timestamp(self.clock()))
        try:
            result = RenderResultV1.model_validate_json(
                self._call(
                    "POST",
                    "/v1/render",
                    request.model_dump_json().encode(),
                    timeout=request.budgets.total_seconds + PICKUP_ALLOWANCE + 25,
                )
            )
        except (OSError, http.client.HTTPException, ValidationError):
            return _unavailable(request.request_id, utc_timestamp(self.clock()))
        if result.request_id != request.request_id:
            return _unavailable(request.request_id, utc_timestamp(self.clock()))
        return result


@dataclass(frozen=True)
class RenderClaim:
    request_id: UUID
    render_id: UUID
    routing_key: str
    body: bytes
    url: str
    host: str
    redirects: tuple
    attempt: int
    token: UUID
    reserved_until: datetime


def _host_state(conn, host, next_at):
    conn.execute(
        """INSERT INTO original_host_state(host,next_request_at,last_error_code,http_status)
        VALUES(%s,%s,NULL,NULL) ON CONFLICT(host) DO UPDATE SET
        next_request_at=GREATEST(original_host_state.next_request_at,EXCLUDED.next_request_at)""",
        (host, next_at),
    )


def enqueue_render(conn, event, routing_key, url, redirects, now, settings):
    """Queue one render in the caller's transaction; returns the interim retry time."""
    if routing_key not in REQUEST_ROUTES:
        raise ValueError("unsupported render request route")
    try:
        RenderRequestV1(
            request_id=uuid4(),
            url=url,
            deadline_at=now,
            budgets=RequestBudgets(**settings.budgets.model_dump()),
        )
    except ValidationError:
        return None
    now = utc_timestamp(now)
    conn.execute(
        """INSERT INTO render_jobs(request_id,render_id,routing_key,body,url,host,redirects,
        state,next_attempt_at,created_at,updated_at)
        VALUES(%s,%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s) ON CONFLICT(request_id) DO NOTHING""",
        (
            event.payload.request_id,
            uuid4(),
            routing_key,
            encode_event(event),
            url,
            _host(url),
            Jsonb(list(redirects)),
            now,
            now,
            now,
        ),
    )
    window = (settings.budgets.total_seconds + LEASE_MARGIN) * settings.max_attempts
    return now + timedelta(seconds=window + sum(RETRY_DELAYS[: settings.max_attempts - 1]))


def render_pending(conn, request_id):
    return (
        conn.execute(
            "SELECT 1 FROM render_jobs WHERE request_id=%s AND state IN ('pending','leased')",
            (request_id,),
        ).fetchone()
        is not None
    )


class RenderWorker:
    def __init__(self, settings, client=None, clock=_utcnow):
        from .original_processor import CustomOriginalProcessor, OriginalProcessor

        self.database = settings.database
        self.content = settings.config.content
        self.rendering = self.content.rendering
        self.client = client or RenderClient(self.rendering, clock)
        self.clock = clock
        self.processors = {
            "vacancy.description.requested": OriginalProcessor(self.content, clock=clock),
            "custom.description.requested": CustomOriginalProcessor(self.content, clock=clock),
        }

    @property
    def lease_seconds(self):
        return self.rendering.budgets.total_seconds + LEASE_MARGIN

    def run_once(self):
        with transaction(self.database) as conn:
            claim = self.claim(conn, utc_timestamp(self.clock()))
        if claim is None:
            return False
        budgets = self.rendering.budgets
        request = RenderRequestV1(
            request_id=attempt_request_id(claim.render_id, claim.attempt),
            url=claim.url,
            deadline_at=utc_timestamp(self.clock())
            + timedelta(seconds=budgets.total_seconds + PICKUP_ALLOWANCE),
            budgets=RequestBudgets(**budgets.model_dump()),
        )
        result = self.client.render(request)
        with transaction(self.database) as conn:
            self.finish(conn, claim, result, utc_timestamp(self.clock()))
        return True

    # Queue --------------------------------------------------------------------

    def _final(self, conn, routing_key, body, request_id, code, host, now, attempt, stage=None):
        event = decode_event(bytes(body), routing_key)
        processor = self.processors[routing_key]
        processor._emit(
            conn,
            event,
            processor._failure_result(event, code, host, stage=stage, attempts=attempt),
            now,
        )
        conn.execute(
            """UPDATE render_jobs SET state='failed',last_error_code=%s,lease_token=NULL,
            lease_expires_at=NULL,updated_at=%s WHERE request_id=%s""",
            (code, now, request_id),
        )

    def claim(self, conn, now):
        if not conn.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended('render_jobs:slot',0))"
        ).fetchone()[0]:
            return None
        # Lease recovery: an expired slot is retried or, when exhausted, named.
        for request_id, routing_key, body, host, attempt in conn.execute(
            """SELECT request_id,routing_key,body,host,attempt_count FROM render_jobs
            WHERE state='leased' AND lease_expires_at<=%s FOR UPDATE""",
            (now,),
        ).fetchall():
            if attempt >= self.rendering.max_attempts:
                self._final(
                    conn, routing_key, body, request_id, "render_lease_expired", host, now, attempt
                )
            else:
                conn.execute(
                    """UPDATE render_jobs SET state='pending',lease_token=NULL,lease_expires_at=NULL,
                    last_error_code='render_lease_expired',next_attempt_at=%s,updated_at=%s
                    WHERE request_id=%s""",
                    (now, now, request_id),
                )
        if conn.execute("SELECT 1 FROM render_jobs WHERE state='leased'").fetchone():
            return None
        while True:
            row = conn.execute(
                """SELECT r.request_id,r.render_id,r.routing_key,r.body,r.url,r.host,r.redirects,
                r.attempt_count,f.result FROM render_jobs r
                LEFT JOIN original_fetch_results f ON f.request_id=r.request_id
                WHERE r.state='pending' AND r.next_attempt_at<=%s
                AND NOT EXISTS (SELECT 1 FROM original_host_state h
                    WHERE h.host=r.host AND h.next_request_at>%s)
                ORDER BY r.next_attempt_at,r.request_id LIMIT 1 FOR UPDATE OF r SKIP LOCKED""",
                (now, now),
            ).fetchone()
            if row is None:
                return None
            request_id, render_id, route, body, url, host, redirects, attempts, outcome = row
            if outcome is not None and outcome.get("retry_after") is None:
                # The request already has a final outcome (e.g. rendering was disabled
                # meanwhile): never overwrite it.
                conn.execute(
                    """UPDATE render_jobs SET state='completed',last_error_code='superseded',
                    updated_at=%s WHERE request_id=%s""",
                    (now, request_id),
                )
                continue
            token = uuid4()
            expires = now + timedelta(seconds=self.lease_seconds)
            conn.execute(
                """UPDATE render_jobs SET state='leased',attempt_count=attempt_count+1,
                lease_token=%s,lease_expires_at=%s,host_reserved_until=%s,updated_at=%s
                WHERE request_id=%s""",
                (token, expires, expires, now, request_id),
            )
            # Reserve the page host for the render window: the fetcher defers on it.
            _host_state(conn, host, expires)
            return RenderClaim(
                request_id,
                render_id,
                route,
                bytes(body),
                url,
                host,
                tuple(redirects),
                attempts + 1,
                token,
                expires,
            )

    def finish(self, conn, claim, result, now):
        row = conn.execute(
            "SELECT state,lease_token FROM render_jobs WHERE request_id=%s FOR UPDATE",
            (claim.request_id,),
        ).fetchone()
        if row is None or row[0] != "leased" or row[1] != claim.token:
            return False  # the lease was lost; its new owner decides
        # Release the host reservation, then apply gateway cooldowns (never lowered).
        conn.execute(
            "UPDATE original_host_state SET next_request_at=%s WHERE host=%s AND next_request_at=%s",
            (now, claim.host, claim.reserved_until),
        )
        _host_state(conn, claim.host, now + timedelta(seconds=self.content.host_interval_seconds))
        for cooldown in result.host_cooldowns:
            _host_state(conn, cooldown.host, min(cooldown.retry_at, now + timedelta(days=1)))
        provenance = {
            "retrieval_method": "rendered",
            "status": result.status,
            "attempt": claim.attempt,
            "render_request_id": str(attempt_request_id(claim.render_id, claim.attempt)),
            "dom_sha256": result.dom_sha256,
            "request_log_sha256": result.request_log_sha256,
            "renderer": result.renderer.model_dump(mode="json") if result.renderer else None,
            "counters": result.counters.model_dump(mode="json"),
            "denials": sorted({d.code for d in result.denials}),
            "finished_at": result.finished_at.isoformat(),
        }
        conn.execute(
            "UPDATE render_jobs SET provenance=%s,updated_at=%s WHERE request_id=%s",
            (Jsonb(provenance), now, claim.request_id),
        )
        status = result.status
        if status == "rendered" and len(result.dom.encode("utf-8")) > (
            self.rendering.budgets.max_dom_bytes
        ):
            status = "dom_too_large"
        if status == "rendered":
            try:
                self._accept(conn, claim, result, now)
            except PageError as error:
                code = error.code if error.code != "render_required" else "render_incomplete"
                self._final(
                    conn,
                    claim.routing_key,
                    claim.body,
                    claim.request_id,
                    code,
                    claim.host,
                    now,
                    claim.attempt,
                    stage="extraction",
                )
            return True
        if status == "render_incomplete" and "request_budget" in provenance["denials"]:
            self._final(
                conn,
                claim.routing_key,
                claim.body,
                claim.request_id,
                "render_request_budget",
                claim.host,
                now,
                claim.attempt,
            )
            return True
        if status in TRANSIENT and (
            status == "render_busy" or claim.attempt < self.rendering.max_attempts
        ):
            busy = status == "render_busy"
            delay = BUSY_DELAY if busy else RETRY_DELAYS[min(claim.attempt, 2) - 1]
            conn.execute(
                """UPDATE render_jobs SET state='pending',lease_token=NULL,lease_expires_at=NULL,
                attempt_count=attempt_count-%s,next_attempt_at=%s,last_error_code=%s,updated_at=%s
                WHERE request_id=%s""",
                (int(busy), now + timedelta(seconds=delay), status, now, claim.request_id),
            )
            return True
        self._final(
            conn,
            claim.routing_key,
            claim.body,
            claim.request_id,
            FINAL_CODES[status],
            claim.host,
            now,
            claim.attempt,
        )
        return True

    def _accept(self, conn, claim, result, now):
        """The unchanged extractor, one exact job, the requested identity."""
        event = decode_event(claim.body, claim.routing_key)
        processor = self.processors[claim.routing_key]
        request = event.payload
        page = extract_job_page(result.final_url, result.dom, "text/html")
        if len(page.jobs) != 1:
            raise PageError("ambiguous_job" if len(page.jobs) > 1 else "missing_description")
        identity = canonical_job_link(result.final_url)
        if identity is None or identity != canonical_job_link(claim.url):
            raise PageError("render_identity_mismatch")
        job = page.jobs[0]
        if job.quality != "complete":
            raise PageError("missing_description")
        text = "\n".join(value for value in (job.title, job.company, job.text) if value)
        if len(text) > 150000:
            raise PageError("description_too_large")
        content = VacancyContent(
            origin="original_page",
            key=identity,
            text=text,
            fetched_at=now,
            source=request.publication,
            parent=request.parent,
            job_url=identity,
            quality="complete",
            adapter=("rendered_" + str(job.source_kind))[:100],
            notify=request.notify,
        )
        value = processor._result(
            request,
            outcome="fetched",
            content=content,
            redirects=list(claim.redirects),
            diagnostic_attempts=claim.attempt,
        )
        target = canonical_job_link(request.target_url)
        for alias in sorted({target, identity} - {None}):
            conn.execute(
                """INSERT INTO original_fetch_cache(url,final_url,result,fetched_at,expires_at,extraction_version)
                VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(url) DO UPDATE SET
                final_url=EXCLUDED.final_url,result=EXCLUDED.result,
                fetched_at=EXCLUDED.fetched_at,expires_at=EXCLUDED.expires_at,extraction_version=EXCLUDED.extraction_version""",
                (
                    alias,
                    identity,
                    Jsonb(value.model_dump(mode="json")),
                    now,
                    now + timedelta(seconds=self.content.cache_ttl_seconds),
                    self.content.extraction_fingerprint
                    if isinstance(request, DescriptionRequestV2)
                    else None,
                ),
            )
        processor._emit(conn, event, value, now)
        conn.execute(
            """UPDATE render_jobs SET state='completed',lease_token=NULL,lease_expires_at=NULL,
            last_error_code=NULL,updated_at=%s WHERE request_id=%s""",
            (now, claim.request_id),
        )


def provenance(conn, request_id):
    row = conn.execute(
        "SELECT state,provenance FROM render_jobs WHERE request_id=%s", (request_id,)
    ).fetchone()
    return None if row is None else {"state": row[0], **(row[1] or {})}
