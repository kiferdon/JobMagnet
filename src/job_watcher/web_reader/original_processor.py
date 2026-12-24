"""Durable, independently throttled retrieval of public original descriptions.

The transport owns URL/DNS/TLS safety; this worker owns database fences, bounded
attempts, host scheduling and provenance. It never reads a Hirify/session gate.

original_fetch_results registers the immutable UUID/hash and latest outcome,
including interim failed results with retry_after. Those remain resumable;
completed_at records that outcome's timestamp. Only results without retry_after
are final. This retains request fencing across failure-transaction rollbacks.
"""

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.config_content import ContentSettings
from job_watcher.contracts.base import utc_timestamp
from job_watcher.contracts.content import (
    DescriptionRequest,
    DescriptionResult,
    DescriptionRequestV2,
    DescriptionResultV2,
    LinkDiscoverySnapshot,
    VacancyContent,
)
from job_watcher.contracts.events import EventEnvelope, EventEnvelopeV2
from job_watcher.domain.job_links import canonical_job_link, telegram_post_reference
from job_watcher.infrastructure.jobs import JobFailure, publish_job_failure
from job_watcher.infrastructure.outbox import enqueue_event
from .job_adapters import extract_public_api, public_api_request
from .job_pages import PageError, extract_job_page
from .readable_pages import post_identifier
from .safe_http import FetchError, fetch_url


def _utcnow():
    return datetime.now(UTC)


def _host(url):
    return (urlsplit(url).hostname or "").lower().rstrip(".")


def _request_hash(request):
    return sha256(
        json.dumps(request.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _lock(conn, name):
    return conn.execute(
        "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0))", (name,)
    ).fetchone()[0]


def _host_state(conn, host, next_at, code=None, status=None):
    conn.execute(
        """INSERT INTO original_host_state(host,next_request_at,last_error_code,http_status)
        VALUES(%s,%s,%s,%s) ON CONFLICT(host) DO UPDATE SET
        next_request_at=GREATEST(original_host_state.next_request_at,EXCLUDED.next_request_at),
        last_error_code=EXCLUDED.last_error_code,http_status=EXCLUDED.http_status""",
        (host, next_at, code, status),
    )


def _retry_date(value, now):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)) or isinstance(value, str) and value.isdigit():
            seconds = max(0, min(float(value), 86400))
            return now + timedelta(seconds=seconds)
        date = utc_timestamp(parsedate_to_datetime(value))
        return min(max(date, now), now + timedelta(days=1))
    except (ValueError, TypeError, OverflowError):
        return None


_STAGE_LABELS = {
    "dns": "while resolving the hostname",
    "connect": "while connecting",
    "tls": "during the TLS handshake",
    "headers": "while waiting for response headers",
    "body": "while reading the response body",
}
# Transport failures that a later bounded durable retry may resolve.
_TRANSIENT_CODES = frozenset(
    {"timeout", "dns_error", "connection_error", "tls_error", "partial_response"}
)


def _diagnostics(values):
    """Remove safe diagnostics from result values; only v2 results carry them."""
    found = {}
    for key in ("diagnostic_stage", "diagnostic_attempts"):
        value = values.pop(key, None)
        if value is not None:
            found[key] = value
    return found


def _discovery_scope(url):
    """Post/shortlink targets whose evidence expires on the discovery TTL.

    Mirrors the matcher's scope rule from the shared readable-page parser; the
    services exchange events, so neither imports the other's module.
    """
    return bool(url) and (
        post_identifier(url) is not None or (urlsplit(url).hostname or "") == "lnkd.in"
    )


def _observed_at(result, stored_at):
    """Original observation time of a cached result (never the cache-hit time)."""
    value = (result.get("discovery") or {}).get("observed_at") or (result.get("content") or {}).get(
        "fetched_at"
    )
    try:
        return utc_timestamp(datetime.fromisoformat(value)) if value else stored_at
    except (TypeError, ValueError):
        return stored_at


def _http_code(error):
    status = error.http_status
    return {
        401: "login_required",
        403: "access_denied",
        404: "not_found",
        410: "not_found",
        429: "rate_limited",
        999: "access_denied",
    }.get(status, error.code)


class OriginalReadFailure(JobFailure):
    """Carries safe context across the rolled-back handler/failure transactions."""

    def __init__(
        self,
        event,
        code,
        *,
        host=None,
        http_status=None,
        touched=None,
        retry_after=0,
        reset_at=None,
        defer=False,
        stage=None,
        attempts=None,
    ):
        super().__init__(code, retry_after=retry_after, reset_at=reset_at, defer=defer)
        self.event = event
        self.request = event.payload
        self.host = host
        self.http_status = http_status
        self.touched = dict(touched or {})
        self.stage = stage
        self.attempts = attempts


class OriginalProcessor:
    request_type = DescriptionRequest
    result_type = DescriptionResult
    result_route = "vacancy.description.resolved"
    request_route = "vacancy.description.requested"

    def _result(self, request, **values):
        model = (
            DescriptionResultV2 if isinstance(request, DescriptionRequestV2) else self.result_type
        )
        diagnostics = _diagnostics(values)
        if isinstance(request, DescriptionRequestV2):
            values.update(
                retrieval_generation=request.retrieval_generation,
                extraction_version=request.extraction_version,
                **diagnostics,
            )
        return model(
            request_id=request.request_id,
            publication=request.publication,
            target_url=request.target_url,
            **values,
        )

    def __init__(self, settings: ContentSettings, fetcher=fetch_url, clock=_utcnow):
        self.settings = settings
        self.fetcher = fetcher
        self.clock = clock

    def _emit(self, conn, event, result, now):
        payload = result.model_dump(mode="json")
        previous = conn.execute(
            "SELECT request_hash,result,progress_published_at,progress_retry_at FROM original_fetch_results WHERE request_id=%s FOR UPDATE",
            (result.request_id,),
        ).fetchone()
        # Keep the worker's exact retry schedule durable without publishing a
        # fresh event for every observation. Refresh the matcher well before its
        # one-hour stale-retry grace expires.
        same_retry = bool(
            previous
            and previous[0] == _request_hash(event.payload)
            and previous[1].get("outcome") == payload["outcome"] == "failed"
            and previous[2] is not None
            and previous[2] > now - timedelta(minutes=10)
            and previous[3] is not None
            and result.retry_after is not None
            and result.retry_after <= previous[3] + timedelta(minutes=15)
            and previous[1].get("retry_after") is not None
            and payload.get("retry_after") is not None
            and {k: v for k, v in previous[1].items() if k != "retry_after"}
            == {k: v for k, v in payload.items() if k != "retry_after"}
        )
        registered = conn.execute(
            """INSERT INTO original_fetch_results(request_id,request_hash,result,completed_at,progress_published_at,progress_retry_at)
            VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(request_id) DO UPDATE SET
            result=EXCLUDED.result,completed_at=EXCLUDED.completed_at,
            progress_published_at=coalesce(EXCLUDED.progress_published_at,original_fetch_results.progress_published_at),
            progress_retry_at=CASE WHEN EXCLUDED.progress_published_at IS NULL
                THEN original_fetch_results.progress_retry_at ELSE EXCLUDED.progress_retry_at END
            WHERE original_fetch_results.request_hash=EXCLUDED.request_hash
            AND original_fetch_results.result->>'outcome'='failed'
            AND original_fetch_results.result->>'retry_after' IS NOT NULL
            AND (original_fetch_results.result IS DISTINCT FROM EXCLUDED.result
                OR (EXCLUDED.progress_published_at IS NOT NULL AND EXCLUDED.result->>'retry_after' IS NOT NULL))
            RETURNING request_id""",
            (
                result.request_id,
                _request_hash(event.payload),
                Jsonb(payload),
                now,
                None if same_retry else now,
                None if same_retry else result.retry_after,
            ),
        ).fetchone()
        if registered is None or same_retry:
            return
        enqueue_event(
            conn,
            self.result_route,
            (EventEnvelopeV2 if isinstance(result, DescriptionResultV2) else EventEnvelope)(
                event_id=uuid4(),
                schema_version=2 if isinstance(result, DescriptionResultV2) else 1,
                occurred_at=now,
                correlation_id=event.correlation_id,
                payload=result,
            ),
        )

    def _failure_result(
        self, event, code, host=None, status=None, retry_after=None, stage=None, attempts=None
    ):
        reason = {
            "access_denied": "The website denied access",
            "login_required": "The description requires signing in",
            "not_found": "The job page is missing or has been removed",
            "job_archived": "The employer archived this vacancy",
            "rate_limited": "The website limited requests",
            "timeout": "The website did not respond within the configured time limit",
            "blocked_address": "The hostname resolved to a non-public or blocked network address",
            "missing_description": "The page opened but no complete job description was found",
            "render_required": (
                "The page is a JavaScript application shell without the job description; "
                "rendering is not available"
            ),
            "unsupported_extraction": (
                "The page delivered job data in a format with no supported exact extractor"
            ),
            "ambiguous_job": "The page contains multiple jobs without an exact match to the requested job",
            "response_too_large": "The response exceeded the configured size limit",
            "partial_response": "The response ended before the complete page was received",
            "attempt_limit": "The connection attempt limit for this retrieval was reached",
            "render_queued": (
                "The page is a JavaScript application shell; a sandboxed render is queued"
            ),
            "renderer_unavailable": "The sandboxed JavaScript renderer is unavailable",
            "render_incomplete": (
                "The rendered page was incomplete (a resource was blocked, failed or "
                "did not settle), so it was not accepted"
            ),
            "render_failed": "The page did not render successfully",
            "render_dom_too_large": "The rendered page exceeded the configured size limit",
            "render_request_budget": "The page exceeded the sandboxed renderer request budget",
            "retrieval_deferred_timeout": "The request waited a day for retrieval capacity",
            "renderer_timeout": "The page did not finish rendering within the time limit",
            "renderer_crashed": "The renderer stopped before the page finished rendering",
            "renderer_cancelled": "The render was cancelled before it finished",
            "render_lease_expired": "The render did not complete within its lease",
            "render_identity_mismatch": (
                "The rendered page navigated away from the requested job page"
            ),
            "retrieval_abandoned": "Retrieval attempts ran out before the page could be read",
        }.get(code, code.replace("_", " "))
        status_text = f" (HTTP {status})" if status else ""
        if stage in _STAGE_LABELS and code in _TRANSIENT_CODES | {"attempt_limit"}:
            status_text += f" {_STAGE_LABELS[stage]}"
            if attempts and attempts > 1:
                status_text += f" after {attempts} connection attempts"
        next_step = (
            "A retry is scheduled; the source post is preserved."
            if retry_after
            else "The source post is preserved; review it or retry retrieval."
        )
        return self._result(
            event.payload,
            outcome="failed",
            error_code=code,
            http_status=status if status is not None and 100 <= status <= 599 else None,
            retry_after=retry_after,
            message=f"{host or _host(event.payload.target_url)}: {reason}{status_text}. {next_step}"[
                :500
            ],
            diagnostic_stage=stage,
            diagnostic_attempts=attempts,
        )

    def _cached(self, request, payload):
        # Rebind only route/owner identities; never rewrite the web observation time.
        content = payload.get("content")
        if content:
            content = VacancyContent.model_validate_json(
                json.dumps(
                    {
                        **content,
                        "source": request.publication.model_dump(mode="json")
                        if request.publication
                        else None,
                        "parent": request.parent.model_dump(mode="json")
                        if request.parent
                        else None,
                        "notify": request.notify,
                        "source_url": content.get("source_url")
                        if content.get("quality") == "fragment"
                        else None,
                    }
                )
            )
        discovery = payload.get("discovery") if isinstance(request, DescriptionRequestV2) else None
        values = dict(
            outcome="cached" if content else "discovery" if discovery else "listing",
            content=content,
            links=payload.get("links", []),
            redirects=payload.get("redirects", []),
        )
        if discovery:
            values["discovery"] = LinkDiscoverySnapshot.model_validate_json(json.dumps(discovery))
        if not content and not discovery and not values["links"]:
            values.update(outcome="failed", error_code="missing_description")
        return self._result(request, **values)

    def _decode_result(self, request, payload):
        model = (
            DescriptionResultV2 if isinstance(request, DescriptionRequestV2) else self.result_type
        )
        return model.model_validate_json(json.dumps(payload))

    def handle(self, conn, event):
        request = event.payload
        if not isinstance(request, self.request_type):
            raise ValueError("original retrieval requires DescriptionRequest")
        now = utc_timestamp(self.clock())
        if not _lock(conn, "original_fetch:request:" + str(request.request_id)):
            raise OriginalReadFailure(event, "original_request_busy", retry_after=1, defer=True)
        existing = conn.execute(
            "SELECT request_hash,result FROM original_fetch_results WHERE request_id=%s",
            (request.request_id,),
        ).fetchone()
        if existing:
            if existing[0] != _request_hash(request):
                raise JobFailure("description_request_conflict", terminal=True)
            old = self._decode_result(request, existing[1])
            if old.outcome != "failed" or old.retry_after is None:
                return
            if (
                old.error_code == "render_queued"
                and self.settings.rendering.enabled
                and self._render_pending(conn, request.request_id)
            ):
                return  # the durable render job owns this request's outcome
            if old.retry_after > now:
                raise OriginalReadFailure(
                    event, "original_request_cooldown", reset_at=old.retry_after, defer=True
                )
        target = canonical_job_link(request.target_url)
        disabled = (
            "content_disabled"
            if not self.settings.enabled
            else "links_disabled"
            if not self.settings.follow_links
            else None
        )
        if disabled or not target or telegram_post_reference(request.target_url):
            code = disabled or (
                "telegram_reference_required"
                if telegram_post_reference(request.target_url)
                else "invalid_url"
            )
            self._emit(conn, event, self._failure_result(event, code), now)
            return
        discovery_target = isinstance(request, DescriptionRequestV2) and (
            _discovery_scope(request.target_url) or _discovery_scope(target)
        )
        if not request.force:
            cached = conn.execute(
                "SELECT result,fetched_at FROM original_fetch_cache WHERE url=%s AND expires_at>%s "
                "AND (%s::text IS NULL OR extraction_version=%s)",
                (
                    target,
                    now,
                    self.settings.extraction_fingerprint
                    if isinstance(request, DescriptionRequestV2)
                    else None,
                    self.settings.extraction_fingerprint,
                ),
            ).fetchone()
            if (
                cached
                and isinstance(request, DescriptionRequestV2)
                and cached[0].get("discovery")
                and cached[0]["discovery"]["post_url"] != target
            ):
                cached = None
            if (
                cached
                and request.publication is None
                and ((cached[0].get("content") or {}).get("quality") == "fragment")
            ):
                cached = None
            if (
                cached
                and discovery_target
                and _observed_at(cached[0], cached[1])
                + timedelta(seconds=self.settings.discovery_cache_ttl_seconds)
                <= now
            ):
                # A cache hit preserves the original observation time, so an
                # entry older than the discovery TTL (e.g. a legacy 24 h entry)
                # would make the matcher re-request it immediately: refetch.
                cached = None
            if cached:
                self._emit(conn, event, self._cached(request, cached[0]), now)
                return
        if not any(
            _lock(conn, f"original_fetch:global:{slot}")
            for slot in range(self.settings.max_in_flight)
        ):
            raise OriginalReadFailure(event, "original_capacity", retry_after=1, defer=True)
        started = time.monotonic()
        touched = {}
        held_hosts = set()
        last_call = {}
        active = []

        def current_time():
            return max(
                utc_timestamp(self.clock()), now + timedelta(seconds=time.monotonic() - started)
            )

        def next_allowed():
            return (
                current_time()
                if self.settings.host_interval_seconds
                else utc_timestamp(self.clock())
            ) + timedelta(seconds=self.settings.host_interval_seconds)

        def settle_hop():
            # The transport calls before_request once per hop, but a hop may
            # open several sockets (validated address fallback). The hop has
            # finished when the next hook runs or the fetch returns, so the
            # host's interval/cooldown restarts after its last actual attempt.
            # The transaction-scoped host lock is held throughout, so no other
            # worker contacts that host while those attempts are in progress.
            while active:
                host = active.pop()
                last_call[host] = time.monotonic()
                touched[host] = max(touched[host], next_allowed())
                _host_state(conn, host, touched[host])

        def before_request(url):
            settle_hop()
            host = _host(url)
            if host not in held_hosts:
                if not _lock(conn, "original_fetch:host:" + host):
                    raise OriginalReadFailure(
                        event,
                        "original_host_busy",
                        host=host,
                        touched=touched,
                        retry_after=1,
                        defer=True,
                    )
                held_hosts.add(host)
                row = conn.execute(
                    "SELECT next_request_at FROM original_host_state WHERE host=%s", (host,)
                ).fetchone()
                if row and row[0] > current_time():
                    raise OriginalReadFailure(
                        event,
                        "original_host_cooldown",
                        host=host,
                        touched=touched,
                        reset_at=row[0],
                        defer=True,
                    )
            elif host in last_call:
                # A same-host redirect is a second real request. Wait only within
                # this fetch's total deadline; other-worker cooldowns defer above.
                wait = last_call[host] + self.settings.host_interval_seconds - time.monotonic()
                if wait > 0:
                    remaining = self.settings.total_timeout_seconds - (time.monotonic() - started)
                    if wait >= remaining:
                        raise OriginalReadFailure(
                            event,
                            "original_host_cooldown",
                            host=host,
                            touched=touched,
                            reset_at=touched[host],
                            defer=True,
                        )
                    time.sleep(wait)
            last_call[host] = time.monotonic()
            touched[host] = next_allowed()
            _host_state(conn, host, touched[host])
            active.append(host)

        endpoint = public_api_request(target)
        linkedin = re.fullmatch(r"https://www\.linkedin\.com/jobs/view/([1-9]\d*)", target)
        if linkedin:
            endpoint = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/" + linkedin[1]
        fetch_target = endpoint or target
        try:
            try:
                document = self.fetcher(
                    fetch_target,
                    timeout_seconds=self.settings.fetch_timeout_seconds,
                    total_timeout_seconds=self.settings.total_timeout_seconds,
                    max_response_bytes=self.settings.max_response_bytes,
                    max_redirects=self.settings.max_redirects,
                    max_address_attempts=self.settings.max_address_attempts,
                    max_total_attempts=self.settings.max_total_attempts,
                    address_timeout_seconds=self.settings.address_timeout_seconds,
                    before_request=before_request,
                )
            finally:
                settle_hop()
            attempts = getattr(document, "attempts", None)
            if not 200 <= document.status < 300:
                raise FetchError(
                    "http_error",
                    host=_host(document.url),
                    http_status=document.status,
                    retry_after=document.headers.get("retry-after"),
                )
            if endpoint and not linkedin:
                page = extract_public_api(target, document.body)
            else:
                page = extract_job_page(
                    target if linkedin else document.url, document.body, document.content_type
                )
            if len(page.jobs) > 1:
                raise PageError("ambiguous_job")
            snapshot = None
            if page.discovery is not None and isinstance(request, DescriptionRequestV2):
                snapshot = LinkDiscoverySnapshot(
                    post_url=target,
                    final_url=document.url,
                    redirects=list(document.redirects),
                    post_key=page.discovery.post_key,
                    author_key=page.discovery.author_key,
                    observed_at=current_time(),
                    document_sha256=sha256(document.body).hexdigest(),
                    links=list(page.discovery.links),
                    complete=page.discovery.complete,
                )
            if page.jobs:
                job = page.jobs[0]
                identity = target if endpoint else canonical_job_link(document.url)
                partial = job.quality == "fragment"
                if partial and request.publication is None:
                    raise PageError("missing_description")
                text = (
                    job.text
                    if partial
                    else "\n".join(value for value in (job.title, job.company, job.text) if value)
                )
                if len(text) > 150000:
                    raise PageError("description_too_large")
                content = VacancyContent(
                    origin="original_page",
                    key=identity,
                    text=text,
                    fetched_at=current_time(),
                    source=request.publication,
                    parent=request.parent,
                    source_url=identity if partial else None,
                    job_url=None if partial else identity,
                    quality=job.quality,
                    adapter=job.source_kind,
                    notify=request.notify,
                )
                result = self._result(
                    request,
                    outcome="fetched",
                    content=content,
                    redirects=list(document.redirects),
                    diagnostic_attempts=attempts,
                    **({"discovery": snapshot} if snapshot else {}),
                )
            elif snapshot is not None:
                result = self._result(
                    request,
                    outcome="discovery",
                    discovery=snapshot,
                    links=list(page.candidate_links),
                    redirects=list(document.redirects),
                    diagnostic_attempts=attempts,
                )
            elif page.candidate_links:
                if len(page.candidate_links) > 1000:
                    raise PageError("listing_too_large")
                result = self._result(
                    request,
                    outcome="listing",
                    links=list(page.candidate_links),
                    redirects=list(document.redirects),
                    diagnostic_attempts=attempts,
                )
            else:
                raise PageError("missing_description")
        except FetchError as error:
            code = _http_code(error)
            if (
                error.http_status in {408, 425, 429}
                or 500 <= (error.http_status or 0) <= 599
                or error.code in _TRANSIENT_CODES
            ):
                raise OriginalReadFailure(
                    event,
                    code,
                    host=error.host or _host(fetch_target),
                    http_status=error.http_status,
                    touched=touched,
                    reset_at=_retry_date(error.retry_after, now),
                    stage=getattr(error, "stage", None),
                    attempts=getattr(error, "attempts", None),
                ) from None
            self._emit(
                conn,
                event,
                self._failure_result(
                    event,
                    code,
                    error.host,
                    error.http_status,
                    stage=getattr(error, "stage", None),
                    attempts=getattr(error, "attempts", None),
                ),
                current_time(),
            )
            return
        except PageError as error:
            if (
                error.code == "render_required"
                and not endpoint
                and self._queue_render(conn, event, document, current_time(), attempts)
            ):
                return
            # Transport success (even after address fallback) is not retrieval
            # success: a shell/incomplete page stays a named extraction failure.
            self._emit(
                conn,
                event,
                self._failure_result(
                    event,
                    error.code,
                    _host(document.url),
                    stage="extraction",
                    attempts=attempts,
                ),
                current_time(),
            )
            return
        completed = current_time()
        aliases = {target}
        if not endpoint:
            aliases.add(canonical_job_link(document.url))
        for alias in aliases - {None}:
            conn.execute(
                """INSERT INTO original_fetch_cache(url,final_url,result,fetched_at,expires_at,extraction_version)
                VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(url) DO UPDATE SET
                final_url=EXCLUDED.final_url,result=EXCLUDED.result,
                fetched_at=EXCLUDED.fetched_at,expires_at=EXCLUDED.expires_at,extraction_version=EXCLUDED.extraction_version""",
                (
                    alias,
                    target if endpoint else document.url,
                    Jsonb(result.model_dump(mode="json")),
                    completed,
                    completed
                    + timedelta(
                        seconds=self.settings.discovery_cache_ttl_seconds
                        if page.discovery is not None
                        or (discovery_target and _discovery_scope(alias))
                        else self.settings.cache_ttl_seconds
                    ),
                    self.settings.extraction_fingerprint
                    if isinstance(request, DescriptionRequestV2)
                    else None,
                ),
            )
        self._emit(conn, event, result, completed)

    def _render_pending(self, conn, request_id):
        from .render_worker import render_pending

        return render_pending(conn, request_id)

    def _queue_render(self, conn, event, document, now, attempts):
        """Enqueue an explicit shell for sandboxed rendering (opt-in, allowlisted)."""
        rendering = self.settings.rendering
        host = _host(document.url)
        if not rendering.enabled or not rendering.host_allowed(host):
            return False
        from .render_worker import enqueue_render

        retry_at = enqueue_render(
            conn, event, self.request_route, document.url, document.redirects, now, rendering
        )
        if retry_at is None:
            return False
        self._emit(
            conn,
            event,
            self._failure_result(
                event,
                "render_queued",
                host,
                retry_after=retry_at,
                stage="extraction",
                attempts=attempts,
            ),
            now,
        )
        return True

    def record_failure(self, conn, error, now):
        """Run after fail_job, in its fenced transaction, following handler rollback."""
        if not isinstance(error, OriginalReadFailure):
            return
        now = utc_timestamp(now)
        row = conn.execute(
            "SELECT state,next_attempt_at,created_at FROM jobs WHERE event_id=%s FOR UPDATE",
            (error.event.event_id,),
        ).fetchone()
        if row is None or row[0] not in {"pending", "failed"}:
            return
        pending = row[0] == "pending"
        defer_deadline = row[2] + timedelta(days=1)
        if pending and error.defer and defer_deadline <= now:
            code = "retrieval_deferred_timeout"
            attempt_count = conn.execute(
                "UPDATE jobs SET state='failed',last_error_code=%s WHERE event_id=%s RETURNING attempt_count",
                (code, error.event.event_id),
            ).fetchone()[0]
            self._emit(conn, error.event, self._failure_result(error.event, code, error.host), now)
            publish_job_failure(conn, "web_reader", error.event, attempt_count, now, code)
            return
        retry_at = row[1] if pending else None
        if pending and error.defer and retry_at > defer_deadline:
            retry_at = defer_deadline
            conn.execute(
                "UPDATE jobs SET next_attempt_at=%s WHERE event_id=%s",
                (retry_at, error.event.event_id),
            )
        # A consistent order also avoids row-lock cycles when two failed
        # redirect chains visited the same hosts in opposite orders.
        # A deferred job has its own retry clock. It only contributes host
        # reservations for actual network hops recorded in touched.
        cooldowns = dict(error.touched)
        if error.host and not error.defer:
            cooldowns[error.host] = max(
                error.touched.get(error.host, now), error.reset_at or now, retry_at or now
            )
        for host in sorted(cooldowns):
            _host_state(
                conn,
                host,
                cooldowns[host],
                error.code if host == error.host else None,
                error.http_status if host == error.host else None,
            )
        # A completed UUID cannot be repurposed by an out-of-order retry callback.
        existing = conn.execute(
            "SELECT request_hash FROM original_fetch_results WHERE request_id=%s",
            (error.request.request_id,),
        ).fetchone()
        if existing and existing[0] != _request_hash(error.request):
            return
        self._emit(
            conn,
            error.event,
            self._failure_result(
                error.event,
                error.code,
                error.host,
                error.http_status,
                retry_at,
                stage=error.stage,
                attempts=error.attempts,
            ),
            now,
        )


FINALIZE_BATCH = 20
FINALIZE_INTERVAL_SECONDS = 300


def finalize_exhausted(conn, processors, now, *, limit=FINALIZE_BATCH):
    """Send a final failed result for retrievals whose durable job gave up.

    A job can end ``failed`` without a final result: its lease expired on the last
    attempt, or an unexpected error escaped the handler. The requester then keeps
    an interim ``retrying`` result (or none) forever. ``processors`` maps a request
    route to its processor. Returns the number of results sent.
    """
    from job_watcher.contracts.events import decode_event

    now = utc_timestamp(now)
    # Requesters use the request ID as the event ID, so an indexed lookup excludes
    # nearly every finished job before any body is decoded; the decoded request ID
    # then decides for the rest.
    rows = conn.execute(
        """WITH candidates AS MATERIALIZED (
          SELECT j.event_id,j.routing_key,j.body,
            (convert_from(j.body,'UTF8')::jsonb#>>'{payload,request_id}')::uuid AS request_id
          FROM jobs j WHERE j.state='failed' AND j.routing_key=ANY(%s)
            AND NOT EXISTS(SELECT 1 FROM original_fetch_results x WHERE x.request_id=j.event_id
              AND (x.result->>'outcome'<>'failed' OR x.result->>'retry_after' IS NULL)))
        SELECT c.event_id,c.routing_key,c.body FROM candidates c
        LEFT JOIN original_fetch_results r USING(request_id)
        WHERE r.request_id IS NULL OR (r.result->>'outcome'='failed'
          AND r.result->>'retry_after' IS NOT NULL)
        ORDER BY c.event_id LIMIT %s""",
        (sorted(processors), limit),
    ).fetchall()
    sent = 0
    for event_id, route, body in rows:
        if not conn.execute(
            "SELECT 1 FROM jobs WHERE event_id=%s AND state='failed' FOR UPDATE SKIP LOCKED",
            (event_id,),
        ).fetchone():
            continue  # replayed or taken meanwhile
        event = decode_event(bytes(body), route)
        processor = processors[route]
        request = event.payload
        if not isinstance(request, processor.request_type):
            continue
        previous = conn.execute(
            "SELECT request_hash,result FROM original_fetch_results WHERE request_id=%s",
            (request.request_id,),
        ).fetchone()
        if previous and previous[0] != _request_hash(request):
            continue
        old = previous[1] if previous else {}
        if old.get("error_code") == "render_queued" and processor._render_pending(
            conn, request.request_id
        ):
            continue  # the durable render job owns this request's outcome
        code = old.get("error_code")
        # Deferral codes (busy/cooldown/capacity/render queue) describe scheduling,
        # not the page itself.
        if not code or code.startswith("original_") or code == "render_queued":
            code = "retrieval_abandoned"
        processor._emit(
            conn,
            event,
            processor._failure_result(
                event,
                code,
                status=old.get("http_status"),
                stage=old.get("diagnostic_stage"),
                attempts=old.get("diagnostic_attempts"),
            ),
            now,
        )
        sent += 1
    return sent


class CustomOriginalProcessor(OriginalProcessor):
    """Owner requests share all transport, cache, throttling and retry fences."""

    from job_watcher.contracts.content import CustomDescriptionRequest, CustomDescriptionResult

    request_type = CustomDescriptionRequest
    result_type = CustomDescriptionResult
    result_route = "custom.description.resolved"
    request_route = "custom.description.requested"

    def _result(self, request, **values):
        _diagnostics(values)  # owner results keep the strict v1 contract
        return self.result_type(
            request_id=request.request_id,
            owner_id=request.owner_id,
            target_url=request.target_url,
            **values,
        )
