"""Isolated PostgreSQL original-retrieval acceptance with synthetic HTTP only."""

from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from job_watcher.config_content import ContentSettings
from job_watcher.contracts.content import DescriptionRequest, PublicationReference
from job_watcher.contracts.events import EventEnvelope, decode_event, encode_event
from job_watcher.infrastructure.inbox import persist_input
from job_watcher.infrastructure.jobs import JobFailure, run_job_once
from job_watcher.web_reader.original_processor import OriginalProcessor
from job_watcher.web_reader.safe_http import FetchError, HTTPDocument
from tests.integration.support import ServiceCase

NOW = datetime(2026, 11, 3, 12, tzinfo=UTC)
URL = "https://careers.example.org/jobs/42"
BODY = (
    '<link rel="canonical" href="https://evil.example/jobs/poison">'
    '<script type="application/ld+json">'
    + json.dumps({"@type": "JobPosting", "description": "<p>Build synthetic games.</p>"})
    + "</script>"
).encode()


def request(url=URL, **updates):
    data = dict(
        request_id=uuid4(),
        publication=PublicationReference(
            source_id="allowed", external_id="101", source_revision=1, content_hash="a" * 64
        ),
        target_url=url,
    )
    data.update(updates)
    return EventEnvelope(
        event_id=uuid4(),
        schema_version=1,
        occurred_at=NOW,
        correlation_id=uuid4(),
        payload=DescriptionRequest(**data),
    )


class Fetcher:
    def __init__(self, *, final=None, error=None, body=BODY, mime="text/html", hops=(), attempts=1):
        self.calls = []
        self.final, self.error, self.body, self.mime, self.hops = final, error, body, mime, hops
        self.attempts = attempts

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        for hop in (url, *self.hops):
            kwargs["before_request"](hop)
        if self.error:
            raise self.error
        return HTTPDocument(
            self.final or url, 200, {}, self.body, self.mime, self.hops, self.attempts
        )


# Synthetic loading shell (structure only): what a JS-rendered careers page
# delivers after transport succeeds on a fallback address.
JS_SHELL = (
    b"<!doctype html><html><head><title>Studio</title></head>"
    b'<body><div id="app"></div><noscript>Enable JavaScript</noscript>'
    b'<script src="/static/app.js"></script></body></html>'
)
SHELL_URL = "https://studio.example.org/job/open/dev/engineer-games"


def request_v2(url=URL, processor=None, **updates):
    from job_watcher.contracts.content import DescriptionRequestV2
    from job_watcher.contracts.events import EventEnvelopeV2

    settings = processor.settings if processor else ContentSettings(enabled=True)
    return EventEnvelopeV2(
        event_id=uuid4(),
        schema_version=2,
        occurred_at=NOW,
        correlation_id=uuid4(),
        payload=DescriptionRequestV2(
            **request(url, **updates).payload.model_dump(),
            retrieval_generation=1,
            extraction_version=settings.extraction_fingerprint,
        ),
    )


class OriginalProcessorTests(ServiceCase):
    def test_repeated_retry_schedule_changes_do_not_flood_progress_events(self):
        event = request()
        processor = self.processor(Fetcher())
        with self.role_connection("web_reader") as conn:
            for seconds in (30, 31, 32):
                result = processor._failure_result(
                    event, "hirify_cooldown", retry_after=NOW + timedelta(seconds=seconds)
                )
                processor._emit(conn, event, result, NOW + timedelta(seconds=seconds - 30))
            self.assertEqual(len(self.results(conn)), 1)
            latest = conn.execute("SELECT result FROM original_fetch_results").fetchone()[0]
            self.assertEqual(
                latest["retry_after"],
                (NOW + timedelta(seconds=32)).isoformat().replace("+00:00", "Z"),
            )
            changed = processor._failure_result(
                event, "timeout", retry_after=NOW + timedelta(seconds=60)
            )
            processor._emit(conn, event, changed, NOW + timedelta(seconds=3))
            self.assertEqual(len(self.results(conn)), 2)
            processor._emit(
                conn, event, processor._failure_result(event, "timeout"), NOW + timedelta(seconds=4)
            )
            self.assertEqual(len(self.results(conn)), 3)
            processor.handle(conn, event)
            self.assertEqual(len(self.results(conn)), 3)

    def test_long_cooldown_refreshes_matcher_deadline_without_progress_spam(self):
        event = request()
        processor = self.processor(Fetcher())
        with self.role_connection("web_reader") as conn:
            for offset in (0, 60, 599, 600, 601):
                now = NOW + timedelta(seconds=offset)
                processor._emit(
                    conn,
                    event,
                    processor._failure_result(
                        event, "original_host_cooldown", retry_after=now + timedelta(seconds=30)
                    ),
                    now,
                )
            self.assertEqual(
                sorted(item.retry_after for item in self.results(conn)),
                [NOW + timedelta(seconds=30), NOW + timedelta(seconds=630)],
            )
            far_retry = NOW + timedelta(hours=4)
            processor._emit(
                conn,
                event,
                processor._failure_result(event, "original_host_cooldown", retry_after=far_retry),
                NOW + timedelta(seconds=602),
            )
            self.assertIn(far_retry, [item.retry_after for item in self.results(conn)])

    def test_a_day_of_host_deferrals_ends_with_an_authoritative_result(self):
        event = request()
        fetcher = Fetcher()
        processor = self.processor(fetcher)
        settings = self.queue(event)
        deadline = NOW + timedelta(seconds=30)
        with self.role_connection("web_reader") as conn:
            conn.execute("UPDATE jobs SET created_at=%s", (deadline - timedelta(days=1),))
            conn.execute(
                "INSERT INTO original_host_state(host,next_request_at) VALUES(%s,%s)",
                ("careers.example.org", NOW + timedelta(minutes=5)),
            )
        run_job_once(settings, processor.handle, lambda: NOW, on_failure=processor.record_failure)
        with self.role_connection("web_reader") as conn:
            self.assertEqual(self.results(conn)[0].retry_after, deadline)
            self.assertEqual(
                conn.execute("SELECT next_attempt_at FROM jobs").fetchone()[0], deadline
            )
        processor.clock = lambda: deadline
        run_job_once(
            settings, processor.handle, lambda: deadline, on_failure=processor.record_failure
        )
        with self.role_connection("web_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT state,attempt_count FROM jobs").fetchone(), ("failed", 0)
            )
            result = next(item for item in self.results(conn) if item.retry_after is None)
            self.assertEqual(result.error_code, "retrieval_deferred_timeout")
            from job_watcher.contracts.events import decode_event

            (failure,) = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='processing.failed'"
            ).fetchall()
            payload = decode_event(bytes(failure[0]), "processing.failed").payload
            self.assertEqual(payload.failed_event_id, event.event_id)
            self.assertEqual(payload.error_code, "retrieval_deferred_timeout")
            self.assertEqual(payload.attempts, 0)
            self.assertIsNone(result.retry_after)

    def processor(self, fetcher, **options):
        return OriginalProcessor(
            ContentSettings(enabled=True, host_interval_seconds=0, **options),
            fetcher=fetcher,
            clock=lambda: NOW,
        )

    def results(self, conn):
        return [
            decode_event(bytes(body), route).payload
            for route, body in conn.execute(
                "SELECT routing_key,body FROM outbox WHERE routing_key='vacancy.description.resolved' ORDER BY created_at,event_id"
            )
        ]

    def queue(self, event, **overrides):
        settings = self.settings("web_reader", **overrides)
        with self.role_connection("web_reader") as conn:
            persist_input(conn, "web_reader", "vacancy.description.requested", encode_event(event))
            conn.execute("UPDATE jobs SET next_attempt_at=%s", (NOW,))
        return settings

    def test_fresh_cache_rebinds_provenance_and_exact_request_is_idempotent(self):
        fetcher = Fetcher()
        processor = self.processor(fetcher)
        first = request()
        other_ref = PublicationReference(
            source_id="second", external_id="202", source_revision=2, content_hash="b" * 64
        )
        second = request(publication=other_ref, parent=first.payload.publication, notify=True)
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, first)
            processor.handle(conn, first)
            processor.handle(conn, second)
            values = self.results(conn)
            self.assertEqual(len(values), 2)
            self.assertEqual({v.outcome for v in values}, {"fetched", "cached"})
            cached = next(v for v in values if v.outcome == "cached")
            self.assertEqual(cached.publication, other_ref)
            self.assertEqual(cached.content.source, other_ref)
            self.assertEqual(cached.content.parent, first.payload.publication)
            self.assertTrue(cached.content.notify)
            self.assertEqual(cached.content.text, "Build synthetic games.")
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_results").fetchone()[0], 2
            )
        self.assertEqual(len(fetcher.calls), 1)

    def test_complete_linkedin_post_fetch_and_cache_keep_exact_identity_and_scope(self):
        from tests.unit.test_readable_job_pages import POST, card
        from job_watcher.web_reader.job_pages import extract_job_page

        body = card(extra='<section class="comments"><p>Comment poison</p></section>').encode()
        parsed = extract_job_page(POST, body).jobs[0]
        expected = parsed.title + "\n" + parsed.text
        fetcher = Fetcher(body=body)
        processor = self.processor(fetcher)
        first = request(POST)
        other = PublicationReference(
            source_id="second", external_id="202", source_revision=2, content_hash="b" * 64
        )
        second = request(POST, publication=other, parent=first.payload.publication, notify=True)
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, first)
            processor.handle(conn, first)
            processor.handle(conn, second)
            results = self.results(conn)
            self.assertEqual(len(results), 2)
            for result in results:
                self.assertEqual(
                    (
                        result.content.key,
                        result.content.job_url,
                        result.content.adapter,
                        result.content.quality,
                    ),
                    (POST, POST, "linkedin_post", "complete"),
                )
                self.assertEqual(result.content.text, expected)
                self.assertNotIn("Comment poison", result.content.text)
            cached = next(value for value in results if value.outcome == "cached")
            self.assertEqual(cached.content.source, other)
            self.assertEqual(cached.content.parent, first.payload.publication)
            self.assertTrue(cached.content.notify)
            self.assertEqual(results[0].content.content_sha256, results[1].content.content_sha256)
            self.assertEqual(
                {row[0] for row in conn.execute("SELECT url FROM original_fetch_cache")}, {POST}
            )
        self.assertEqual(len(fetcher.calls), 1)

    def test_linkedin_external_link_failure_never_caches_partial_post(self):
        from tests.unit.test_readable_job_pages import POST, card

        external = "https://studio.example/requisition/42"
        fetcher = Fetcher(body=card(extra=f'<a href="{external}">Apply</a>').encode())
        processor = self.processor(fetcher)
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request(POST))
            listing = self.results(conn)[0]
            self.assertEqual(
                (listing.outcome, listing.links, listing.content), ("listing", [external], None)
            )
            self.assertEqual(listing.redirects, [])
            failed_processor = self.processor(
                Fetcher(error=FetchError("access_denied", host="studio.example", http_status=403))
            )
            failed_processor.handle(conn, request(external))
            failure = next(result for result in self.results(conn) if result.target_url == external)
            self.assertEqual(
                (failure.outcome, failure.error_code, failure.content),
                ("failed", "access_denied", None),
            )
            self.assertEqual(
                {row[0] for row in conn.execute("SELECT url FROM original_fetch_cache")}, {POST}
            )

    def test_post_external_candidate_unsafe_redirect_does_not_create_alias_or_cache(self):
        from job_watcher.web_reader.safe_http import fetch_url
        from tests.unit.test_safe_http import Transport, Response, addresses
        from tests.unit.test_readable_job_pages import POST, card

        external = "https://studio.example/requisition/42"
        transport = Transport(
            Response(status=302, headers={"Location": "http://127.0.0.1/private"})
        )

        def secure_fetch(url, **kwargs):
            return fetch_url(url, resolver=addresses, connection_factory=transport, **kwargs)

        with self.role_connection("web_reader") as conn:
            self.processor(
                Fetcher(body=card(extra=f'<a href="{external}">Apply</a>').encode())
            ).handle(conn, request(POST))
            self.processor(secure_fetch).handle(conn, request(external))
            failure = next(result for result in self.results(conn) if result.target_url == external)
            self.assertEqual(
                (failure.error_code, failure.content, failure.redirects),
                ("blocked_address", None, []),
            )
            self.assertEqual(
                {row[0] for row in conn.execute("SELECT url FROM original_fetch_cache")}, {POST}
            )
        self.assertEqual(len(transport.calls), 1)

    def test_request_uuid_cannot_be_reused_with_changed_hash(self):
        processor = self.processor(Fetcher())
        event = request()
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, event)
        changed = request(request_id=event.payload.request_id, notify=True)
        with self.role_connection("web_reader") as conn:
            with self.assertRaises(JobFailure) as caught:
                processor.handle(conn, changed)
            self.assertEqual(caught.exception.code, "description_request_conflict")
            self.assertTrue(caught.exception.terminal)
            self.assertEqual(len(self.results(conn)), 1)

    def test_verified_redirect_aliases_are_cached_but_canonical_tag_is_ignored(self):
        final = "https://employer.example.org/jobs/42"
        fetcher = Fetcher(final=final, hops=(final,))
        processor = self.processor(fetcher)
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request())
            processor.handle(conn, request(final))
            self.assertEqual(
                {r[0] for r in conn.execute("SELECT url FROM original_fetch_cache")}, {URL, final}
            )
            self.assertEqual({value.content.key for value in self.results(conn)}, {final})
        self.assertEqual(len(fetcher.calls), 1)

    def test_force_and_expired_cache_refetch_and_fetch_limits_are_forwarded(self):
        fetcher = Fetcher()
        processor = self.processor(
            fetcher,
            fetch_timeout_seconds=3,
            total_timeout_seconds=5,
            max_response_bytes=4096,
            max_redirects=1,
        )
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request())
            processor.handle(conn, request(force=True))
            conn.execute("UPDATE original_fetch_cache SET expires_at=%s", (NOW,))
            processor.handle(conn, request())
        self.assertEqual(len(fetcher.calls), 3)
        kwargs = fetcher.calls[0][1]
        self.assertEqual(
            {
                key: kwargs[key]
                for key in (
                    "timeout_seconds",
                    "total_timeout_seconds",
                    "max_response_bytes",
                    "max_redirects",
                )
            },
            {
                "timeout_seconds": 3,
                "total_timeout_seconds": 5,
                "max_response_bytes": 4096,
                "max_redirects": 1,
            },
        )

    def test_nonstandard_999_is_completed_without_retry_or_invalid_wire_status(self):
        fetcher = Fetcher(error=FetchError("http_error", host="www.linkedin.com", http_status=999))
        event = request("https://www.linkedin.com/posts/person_hiring-activity-123-test")
        processor = self.processor(fetcher)
        settings = self.queue(event)
        self.assertTrue(
            run_job_once(
                settings, processor.handle, lambda: NOW, on_failure=processor.record_failure
            )
        )
        with self.role_connection("web_reader") as conn:
            self.assertEqual(conn.execute("SELECT state FROM jobs").fetchone()[0], "completed")
            result = self.results(conn)[0]
            self.assertEqual(
                (result.outcome, result.error_code, result.http_status),
                ("failed", "access_denied", None),
            )
            self.assertIsNone(result.retry_after)
            self.assertIn("HTTP 999", result.message)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_cache").fetchone()[0], 0
            )

    def test_permanent_403_is_a_completed_named_failure_without_cache(self):
        fetcher = Fetcher(
            error=FetchError("http_error", host="careers.example.org", http_status=403)
        )
        event = request()
        processor = self.processor(fetcher)
        settings = self.queue(event)
        self.assertTrue(
            run_job_once(
                settings, processor.handle, lambda: NOW, on_failure=processor.record_failure
            )
        )
        with self.role_connection("web_reader") as conn:
            self.assertEqual(conn.execute("SELECT state FROM jobs").fetchone()[0], "completed")
            value = self.results(conn)[0]
            self.assertEqual(
                (value.outcome, value.error_code, value.http_status),
                ("failed", "access_denied", 403),
            )
            self.assertIsNone(value.retry_after)
            self.assertIn("careers.example.org", value.message)
            self.assertIn("HTTP 403", value.message)
            self.assertIn("source post", value.message)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_cache").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_results").fetchone()[0], 1
            )

    def test_429_retry_is_durable_and_host_cooldown_survives_rollback(self):
        event = request()
        fetcher = Fetcher(
            error=FetchError(
                "http_error", host="careers.example.org", http_status=429, retry_after="90"
            )
        )
        processor = self.processor(fetcher)
        settings = self.queue(event)
        self.assertTrue(
            run_job_once(
                settings, processor.handle, lambda: NOW, on_failure=processor.record_failure
            )
        )
        with self.role_connection("web_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT state,next_attempt_at,attempt_count FROM jobs").fetchone(),
                ("pending", NOW + timedelta(seconds=90), 1),
            )
            result = self.results(conn)[0]
            self.assertEqual(
                (result.error_code, result.retry_after),
                ("rate_limited", NOW + timedelta(seconds=90)),
            )
            self.assertEqual(
                conn.execute("SELECT next_request_at FROM original_host_state").fetchone()[0],
                NOW + timedelta(seconds=90),
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_results").fetchone()[0], 1
            )

    def test_replayed_pending_failure_callback_does_not_duplicate_result_event(self):
        event = request()
        processor = self.processor(Fetcher(error=FetchError("timeout", host="careers.example.org")))
        settings = self.queue(event)

        def replay_failure(conn, error, now):
            processor.record_failure(conn, error, now)
            processor.record_failure(conn, error, now)

        run_job_once(settings, processor.handle, lambda: NOW, on_failure=replay_failure)
        with self.role_connection("web_reader") as conn:
            self.assertEqual(len(self.results(conn)), 1)

    def test_job_that_gives_up_without_a_result_gets_a_final_failure_once(self):
        from job_watcher.web_reader.original_processor import finalize_exhausted

        event = request()
        processor = self.processor(Fetcher(error=FetchError("timeout", host="careers.example.org")))
        settings = self.queue(event)
        run_job_once(settings, processor.handle, lambda: NOW, on_failure=processor.record_failure)
        processors = {processor.request_route: processor}
        with self.role_connection("web_reader") as conn:
            interim = self.results(conn)
            self.assertEqual(len(interim), 1)
            self.assertIsNotNone(interim[0].retry_after)
            # Still retrying: nothing to finalize.
            self.assertEqual(finalize_exhausted(conn, processors, NOW), 0)
            # The last attempt's lease expired: the job failed without a result.
            conn.execute("UPDATE jobs SET state='failed',last_error_code='lease_expired'")
            self.assertEqual(finalize_exhausted(conn, processors, NOW + timedelta(hours=1)), 1)
            final = self.results(conn)[-1]
            self.assertEqual((final.outcome, final.error_code), ("failed", "timeout"))
            self.assertIsNone(final.retry_after)
            self.assertEqual(finalize_exhausted(conn, processors, NOW + timedelta(hours=2)), 0)
            self.assertEqual(len(self.results(conn)), 2)
        # A job that failed before any result reports a named abandonment.
        other = request(url="https://careers.example.org/jobs/43")
        self.queue(other)
        with self.role_connection("web_reader") as conn:
            conn.execute(
                "UPDATE jobs SET state='failed',last_error_code='handler_error' WHERE event_id=%s",
                (other.event_id,),
            )
            self.assertEqual(finalize_exhausted(conn, processors, NOW), 1)
            self.assertEqual(self.results(conn)[-1].error_code, "retrieval_abandoned")

    def test_pending_request_hash_is_fenced_and_exact_retry_can_finish(self):
        event = request()
        fetcher = Fetcher(error=FetchError("timeout", host="careers.example.org"))
        clock = [NOW]
        processor = OriginalProcessor(
            ContentSettings(enabled=True, host_interval_seconds=0),
            fetcher=fetcher,
            clock=lambda: clock[0],
        )
        settings = self.queue(event)
        run_job_once(
            settings, processor.handle, lambda: clock[0], on_failure=processor.record_failure
        )
        changed = request(request_id=event.payload.request_id, notify=True)
        with self.role_connection("web_reader") as conn:
            with self.assertRaises(JobFailure) as caught:
                processor.handle(conn, changed)
            self.assertEqual(caught.exception.code, "description_request_conflict")
        fetcher.error = None
        clock[0] += timedelta(seconds=1)
        run_job_once(
            settings, processor.handle, lambda: clock[0], on_failure=processor.record_failure
        )
        with self.role_connection("web_reader") as conn:
            self.assertEqual(conn.execute("SELECT state FROM jobs").fetchone()[0], "completed")
            stored = conn.execute("SELECT result FROM original_fetch_results").fetchone()[0]
            self.assertEqual(stored["outcome"], "fetched")
            self.assertEqual(len(self.results(conn)), 2)
        self.assertEqual(len(fetcher.calls), 2)

    def test_transient_final_failure_has_no_retry_date_and_is_not_cached(self):
        event = request()
        processor = self.processor(Fetcher(error=FetchError("timeout", host="careers.example.org")))
        settings = self.queue(event, retry={"max_attempts": 1, "delays_seconds": []})
        run_job_once(settings, processor.handle, lambda: NOW, on_failure=processor.record_failure)
        with self.role_connection("web_reader") as conn:
            self.assertEqual(conn.execute("SELECT state FROM jobs").fetchone()[0], "failed")
            result = self.results(conn)[0]
            self.assertEqual(result.error_code, "timeout")
            self.assertIsNone(result.retry_after)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_results").fetchone()[0], 1
            )

    def test_host_interval_defers_without_consuming_attempt_or_hirify_gate(self):
        event = request()
        fetcher = Fetcher()
        processor = self.processor(fetcher)
        settings = self.queue(event)
        with self.role_connection("web_reader") as conn:
            conn.execute(
                "INSERT INTO original_host_state(host,next_request_at) VALUES(%s,%s)",
                ("careers.example.org", NOW + timedelta(seconds=20)),
            )
        run_job_once(settings, processor.handle, lambda: NOW, on_failure=processor.record_failure)
        with self.role_connection("web_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT state,next_attempt_at,attempt_count FROM jobs").fetchone(),
                ("pending", NOW + timedelta(seconds=20), 0),
            )
            self.assertEqual(
                conn.execute("SELECT blocked_code FROM hirify_api_state").fetchone()[0], None
            )
            self.assertEqual(self.results(conn)[0].error_code, "original_host_cooldown")

    def test_job_deferral_does_not_extend_or_overwrite_a_host_cooldown(self):
        event = request()
        fetcher = Fetcher()
        processor = self.processor(fetcher)
        settings = self.queue(event, retry={"max_attempts": 2, "delays_seconds": [120]})
        expires = NOW + timedelta(seconds=2)
        with self.role_connection("web_reader") as conn:
            conn.execute(
                "INSERT INTO original_host_state VALUES(%s,%s,'rate_limited',429)",
                ("careers.example.org", expires),
            )
        run_job_once(settings, processor.handle, lambda: NOW, on_failure=processor.record_failure)
        with self.role_connection("web_reader") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT next_request_at,last_error_code,http_status FROM original_host_state"
                ).fetchone(),
                (expires, "rate_limited", 429),
            )
            self.assertEqual(
                conn.execute("SELECT state,attempt_count FROM jobs").fetchone(), ("pending", 0)
            )
            self.assertEqual(self.results(conn)[0].error_code, "original_host_cooldown")

    def test_global_capacity_and_host_lock_are_nonblocking_deferrals(self):
        for lock_names, expected in [
            (["original_fetch:global:0", "original_fetch:global:1"], "original_capacity"),
            (["original_fetch:host:careers.example.org"], "original_host_busy"),
        ]:
            with self.subTest(expected=expected), self.role_connection("web_reader") as holder:
                for name in lock_names:
                    holder.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (name,))
                with self.role_connection("web_reader") as conn:
                    with self.assertRaises(JobFailure) as caught:
                        self.processor(Fetcher()).handle(conn, request())
                    self.assertEqual(caught.exception.code, expected)
                    self.assertTrue(caught.exception.defer)

    def test_redirect_host_cooldown_is_enforced_and_prior_host_attempt_persists(self):
        final = "https://employer.example.org/jobs/42"
        event = request()
        processor = self.processor(Fetcher(final=final, hops=(final,)))
        settings = self.queue(event)
        with self.role_connection("web_reader") as conn:
            conn.execute(
                "INSERT INTO original_host_state(host,next_request_at) VALUES(%s,%s)",
                ("employer.example.org", NOW + timedelta(seconds=30)),
            )
        run_job_once(settings, processor.handle, lambda: NOW, on_failure=processor.record_failure)
        with self.role_connection("web_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT state,attempt_count FROM jobs").fetchone(), ("pending", 0)
            )
            self.assertEqual(
                {r[0] for r in conn.execute("SELECT host FROM original_host_state")},
                {"careers.example.org", "employer.example.org"},
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_cache").fetchone()[0], 0
            )

    def test_api_descriptor_and_linkedin_guest_endpoint_use_original_identity(self):
        cases = [
            (
                "https://job-boards.greenhouse.io/studio/jobs/123",
                "https://boards-api.greenhouse.io/v1/boards/studio/jobs/123",
                json.dumps({"id": 123, "content": "<p>Build games.</p>"}).encode(),
                "application/json",
            ),
            (
                "https://www.linkedin.com/jobs/view/123",
                "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/123",
                b'<div class="show-more-less-html__markup">Build games.</div>',
                "text/html",
            ),
        ]
        for url, endpoint, body, mime in cases:
            with self.subTest(url=url), self.role_connection("web_reader") as conn:
                fetcher = Fetcher(body=body, mime=mime)
                self.processor(fetcher).handle(conn, request(url))
                self.assertEqual(fetcher.calls[0][0], endpoint)
                result = next(v for v in self.results(conn) if v.target_url == url)
                self.assertEqual((result.content.key, result.content.job_url), (url, url))
                self.assertEqual(result.content.text, "Build games.")
                self.assertIsNone(
                    conn.execute(
                        "SELECT url FROM original_fetch_cache WHERE url=%s", (endpoint,)
                    ).fetchone()
                )

    def test_listing_is_not_merged_and_cached_links_rebind_current_request(self):
        body = (
            '<script type="application/ld+json">'
            + json.dumps(
                [
                    {
                        "@type": "JobPosting",
                        "url": f"https://careers.example.org/jobs/{i}",
                        "description": str(i),
                    }
                    for i in range(60)
                ]
            )
            + "</script>"
        ).encode()
        fetcher = Fetcher(body=body)
        processor = self.processor(fetcher)
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request("https://careers.example.org/jobs"))
            processor.handle(conn, request("https://careers.example.org/jobs"))
            values = self.results(conn)
            self.assertEqual(len(values), 2)
            self.assertTrue(
                all(
                    v.outcome == "listing" and len(v.links) == 60 and v.content is None
                    for v in values
                )
            )
        self.assertEqual(len(fetcher.calls), 1)

    def test_parsing_failure_is_descriptive_and_does_not_poison_cache(self):
        processor = self.processor(Fetcher(body=b"<h1>Welcome</h1>"))
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request())
            result = self.results(conn)[0]
            self.assertEqual(result.error_code, "missing_description")
            self.assertIsNone(result.content)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_cache").fetchone()[0], 0
            )

    def test_versioned_discovery_cache_preserves_observed_time_and_custom_stays_v1(self):
        from tests.unit.test_linkedin_discovery import POST, JOB, html, comment
        from job_watcher.contracts.content import DescriptionRequestV2, CustomDescriptionRequest
        from job_watcher.contracts.events import EventEnvelopeV2
        from job_watcher.web_reader.original_processor import CustomOriginalProcessor

        fetcher = Fetcher(body=html(comment()).encode())
        processor = self.processor(fetcher)

        def event(generation=1, force=False):
            return EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=DescriptionRequestV2(
                    request_id=uuid4(),
                    publication=request().payload.publication,
                    target_url=POST,
                    retrieval_generation=generation,
                    extraction_version=processor.settings.extraction_fingerprint,
                    force=force,
                ),
            )

        first, second = event(), event(2)
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, first)
            processor.handle(conn, first)  # durable restart/outbox redelivery fence
            processor.handle(conn, second)
            values = self.results(conn)
            self.assertEqual(len(values), 2)
            self.assertEqual({x.outcome for x in values}, {"discovery"})
            self.assertEqual(values[0].discovery.observed_at, values[1].discovery.observed_at)
            self.assertEqual(len(fetcher.calls), 1)
            custom = CustomOriginalProcessor(processor.settings, fetcher=fetcher, clock=lambda: NOW)
            owner_request = CustomDescriptionRequest(
                request_id=uuid4(), owner_id="owner", target_url=POST
            )
            custom.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=owner_request,
                ),
            )
            body = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='custom.description.resolved'"
            ).fetchone()[0]
            result = decode_event(bytes(body), "custom.description.resolved")
            self.assertEqual(result.schema_version, 1)
            self.assertEqual(result.payload.outcome, "listing")
            self.assertEqual(result.payload.links, [JOB])
            self.assertNotIn("retrieval_generation", result.payload.model_dump())
            processor.handle(conn, event(3, True))
            self.assertEqual(len(fetcher.calls), 2)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_results").fetchone()[0], 4
            )

    def test_legacy_cache_is_miss_for_source_discovery_and_empty_custom_fails(self):
        from tests.unit.test_linkedin_discovery import POST, html
        from job_watcher.contracts.content import DescriptionRequestV2, CustomDescriptionRequest
        from job_watcher.contracts.events import EventEnvelopeV2
        from job_watcher.web_reader.original_processor import CustomOriginalProcessor

        fetcher = Fetcher(body=html().encode())
        processor = self.processor(fetcher)
        with self.role_connection("web_reader") as conn:
            legacy = processor._failure_result(request(POST), "missing_description").model_dump(
                mode="json"
            )
            from psycopg.types.json import Jsonb

            conn.execute(
                "INSERT INTO original_fetch_cache(url,final_url,result,fetched_at,expires_at) VALUES(%s,%s,%s,%s,%s)",
                (POST, POST, Jsonb(legacy), NOW, NOW + timedelta(days=1)),
            )
            payload = DescriptionRequestV2(
                **request(POST).payload.model_dump(),
                retrieval_generation=1,
                extraction_version=processor.settings.extraction_fingerprint,
            )
            processor.handle(
                conn,
                EventEnvelopeV2(
                    event_id=uuid4(),
                    schema_version=2,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=payload,
                ),
            )
            self.assertEqual(len(fetcher.calls), 1)
            self.assertEqual(self.results(conn)[0].discovery.links, [])
            custom = CustomOriginalProcessor(processor.settings, fetcher=fetcher, clock=lambda: NOW)
            owner_request = CustomDescriptionRequest(
                request_id=uuid4(), owner_id="owner", target_url=POST
            )
            custom.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=owner_request,
                ),
            )
            body = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='custom.description.resolved'"
            ).fetchone()[0]
            value = decode_event(bytes(body), "custom.description.resolved").payload
            self.assertEqual(
                (value.outcome, value.error_code, value.content),
                ("failed", "missing_description", None),
            )


class TransportFallbackProcessorTests(ServiceCase):
    """Task 3: fallback limits, diagnostics and host accounting in the worker."""

    processor = OriginalProcessorTests.processor
    results = OriginalProcessorTests.results
    queue = OriginalProcessorTests.queue

    def test_transport_fallback_limits_are_forwarded_to_fetcher(self):
        fetcher = Fetcher()
        processor = self.processor(
            fetcher, max_address_attempts=1, max_total_attempts=4, address_timeout_seconds=3
        )
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request())
        kwargs = fetcher.calls[0][1]
        self.assertEqual(
            (
                kwargs["max_address_attempts"],
                kwargs["max_total_attempts"],
                kwargs["address_timeout_seconds"],
                kwargs["timeout_seconds"],
                kwargs["total_timeout_seconds"],
            ),
            (1, 4, 3, 15, 30),
        )

    def test_playrix_like_fallback_shell_is_render_required_not_fetched(self):
        from job_watcher.contracts.content import CustomDescriptionRequest
        from job_watcher.web_reader.original_processor import CustomOriginalProcessor

        fetcher = Fetcher(body=JS_SHELL, attempts=2)
        processor = self.processor(fetcher)
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request_v2(SHELL_URL, processor))
            processor.handle(conn, request(SHELL_URL))
            v2, v1 = self.results(conn)
            self.assertEqual(
                (v2.outcome, v2.error_code, v2.content, v2.diagnostic_stage),
                ("failed", "render_required", None, "extraction"),
            )
            self.assertEqual(v2.diagnostic_attempts, 2)
            self.assertIsNone(v2.retry_after)
            self.assertIn("JavaScript", v2.message)
            self.assertIn("rendering is not available", v2.message)
            self.assertEqual(
                (v1.outcome, v1.error_code, v1.content), ("failed", "render_required", None)
            )
            self.assertIsNone(v1.retry_after)
            self.assertNotIn("diagnostic_stage", v1.model_dump())
            custom = CustomOriginalProcessor(processor.settings, fetcher=fetcher, clock=lambda: NOW)
            custom.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=CustomDescriptionRequest(
                        request_id=uuid4(), owner_id="owner", target_url=SHELL_URL
                    ),
                ),
            )
            body = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='custom.description.resolved'"
            ).fetchone()[0]
            owner = decode_event(bytes(body), "custom.description.resolved")
            self.assertEqual(owner.schema_version, 1)
            self.assertEqual(owner.payload.error_code, "render_required")
            self.assertIsNone(owner.payload.retry_after)
            self.assertNotIn("diagnostic_attempts", owner.payload.model_dump())
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_cache").fetchone()[0], 0
            )

    def test_unsupported_embedded_state_is_terminal_named_failure_without_retry(self):
        state = json.dumps({"entities": {"vacancy": {"body": "Synthetic", "pad": "x" * 1600}}})
        body = (
            "<html><head><script>window.__INITIAL_STATE__ = " + state + ";</script></head>"
            '<body><div id="app"></div><script src="/app.js"></script></body></html>'
        ).encode()
        fetcher = Fetcher(body=body)
        processor = self.processor(fetcher)
        with self.role_connection("web_reader") as conn:
            event = request_v2(SHELL_URL, processor)
            processor.handle(conn, event)
            processor.handle(conn, event)  # an exact replay is already final
            (value,) = self.results(conn)
            self.assertEqual(
                (value.outcome, value.error_code, value.diagnostic_stage, value.retry_after),
                ("failed", "unsupported_extraction", "extraction", None),
            )
            self.assertIn("no supported exact extractor", value.message)
            self.assertNotIn("Synthetic", value.message)
            self.assertEqual(len(fetcher.calls), 1)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_cache").fetchone()[0], 0
            )

    def test_fetched_v2_result_reports_attempt_count(self):
        processor = self.processor(Fetcher(attempts=2))
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request_v2(processor=processor))
            value = self.results(conn)[0]
        self.assertEqual((value.outcome, value.diagnostic_attempts), ("fetched", 2))
        self.assertIsNone(value.diagnostic_stage)

    def test_transport_stage_and_attempts_survive_durable_retry(self):
        processor = self.processor(
            Fetcher(
                error=FetchError("timeout", host="careers.example.org", stage="headers", attempts=2)
            )
        )
        event = request_v2(processor=processor)
        settings = self.queue(event)
        run_job_once(settings, processor.handle, lambda: NOW, on_failure=processor.record_failure)
        with self.role_connection("web_reader") as conn:
            self.assertEqual(conn.execute("SELECT state FROM jobs").fetchone()[0], "pending")
            value = self.results(conn)[0]
            self.assertEqual(
                (value.error_code, value.diagnostic_stage, value.diagnostic_attempts),
                ("timeout", "headers", 2),
            )
            self.assertIsNotNone(value.retry_after)
            self.assertIn(
                "while waiting for response headers after 2 connection attempts", value.message
            )

    def test_partial_response_is_retried_with_backoff_and_never_cached(self):
        processor = self.processor(
            Fetcher(
                error=FetchError(
                    "partial_response", host="careers.example.org", stage="body", attempts=1
                )
            )
        )
        event = request_v2(processor=processor)
        settings = self.queue(event)
        run_job_once(settings, processor.handle, lambda: NOW, on_failure=processor.record_failure)
        with self.role_connection("web_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT state,attempt_count FROM jobs").fetchone(), ("pending", 1)
            )
            value = self.results(conn)[0]
            self.assertEqual(
                (value.outcome, value.error_code, value.diagnostic_stage, value.content),
                ("failed", "partial_response", "body", None),
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_cache").fetchone()[0], 0
            )

    def test_attempt_limit_and_certificate_failures_keep_existing_retry_policy(self):
        for error, state in [
            (
                FetchError(
                    "attempt_limit", host="careers.example.org", stage="connect", attempts=6
                ),
                "completed",
            ),
            (
                FetchError("tls_error", host="careers.example.org", stage="tls", attempts=1),
                "pending",
            ),
        ]:
            with self.subTest(code=error.code):
                processor = self.processor(Fetcher(error=error))
                event = request_v2(processor=processor)
                settings = self.queue(event)
                run_job_once(
                    settings, processor.handle, lambda: NOW, on_failure=processor.record_failure
                )
                with self.role_connection("web_reader") as conn:
                    row = conn.execute(
                        "SELECT state FROM jobs WHERE event_id=%s", (event.event_id,)
                    ).fetchone()
                    self.assertEqual(row[0], state)
                    value = [
                        x for x in self.results(conn) if x.request_id == event.payload.request_id
                    ][0]
                    self.assertEqual(
                        (value.error_code, value.diagnostic_stage, value.diagnostic_attempts),
                        (error.code, error.stage, error.attempts),
                    )

    def test_host_cooldown_starts_after_the_last_fallback_attempt(self):
        clock = [NOW]

        class SlowFallbackFetcher(Fetcher):
            def __call__(self, url, **kwargs):
                self.calls.append((url, kwargs))
                kwargs["before_request"](url)
                # Two address attempts (e.g. first stalled at its 5 s cap)
                # happen inside one hop, after the hook.
                clock[0] += timedelta(seconds=10)
                if self.error:
                    raise self.error
                return HTTPDocument(url, 200, {}, self.body, self.mime, (), 2)

        for error in [
            None,
            FetchError("timeout", host="careers.example.org", stage="connect", attempts=2),
        ]:
            with self.subTest(error=error and error.code):
                clock[0] = NOW
                processor = OriginalProcessor(
                    ContentSettings(enabled=True, host_interval_seconds=2),
                    fetcher=SlowFallbackFetcher(error=error),
                    clock=lambda: clock[0],
                )
                event = request(force=True)
                settings = self.queue(event)
                run_job_once(
                    settings,
                    processor.handle,
                    lambda: clock[0],
                    on_failure=processor.record_failure,
                )
                with self.role_connection("web_reader") as conn:
                    next_at = conn.execute(
                        "SELECT next_request_at FROM original_host_state WHERE host=%s",
                        ("careers.example.org",),
                    ).fetchone()[0]
                    self.assertGreaterEqual(next_at, NOW + timedelta(seconds=12))
                    conn.execute("DELETE FROM original_host_state")


class DiscoveryScopeCacheTests(ServiceCase):
    """C1 web-reader side: V2 discovery-scope cache freshness follows observation time."""

    processor = OriginalProcessorTests.processor
    results = OriginalProcessorTests.results

    LEGACY = "https://www.linkedin.com/posts/acme-games_hiring-cpp"
    SHORT = "https://lnkd.in/dAbC123"

    def cases(self):
        from tests.unit.test_readable_job_pages import card

        return [
            (self.LEGACY, Fetcher(body=card().encode())),
            (self.SHORT, Fetcher(final=URL, hops=(URL,))),
        ]

    def make(self, fetcher, clock):
        return OriginalProcessor(
            ContentSettings(enabled=True, host_interval_seconds=0),
            fetcher=fetcher,
            clock=lambda: clock[0],
        )

    def expiry(self, conn, url):
        return conn.execute(
            "SELECT fetched_at,expires_at FROM original_fetch_cache WHERE url=%s", (url,)
        ).fetchone()

    def test_v2_discovery_scope_entries_use_discovery_ttl_even_without_snapshot(self):
        for target, fetcher in self.cases():
            with self.subTest(target=target), self.role_connection("web_reader") as conn:
                clock = [NOW]
                processor = self.make(fetcher, clock)
                processor.handle(conn, request_v2(target, processor))
                value = self.results(conn)[-1]
                self.assertEqual(value.outcome, "fetched")
                self.assertIsNone(value.discovery)
                fetched, expires = self.expiry(conn, target)
                self.assertEqual(
                    expires - fetched,
                    timedelta(seconds=processor.settings.discovery_cache_ttl_seconds),
                )

    def test_v2_discovery_scope_cache_hit_only_within_observation_ttl(self):
        for target, fetcher in self.cases():
            with self.subTest(target=target), self.role_connection("web_reader") as conn:
                clock = [NOW]
                processor = self.make(fetcher, clock)
                processor.handle(conn, request_v2(target, processor))
                ttl = processor.settings.discovery_cache_ttl_seconds
                # A legacy/24 h entry must not outlive the observation's discovery TTL.
                conn.execute(
                    "UPDATE original_fetch_cache SET expires_at=%s", (NOW + timedelta(days=1),)
                )
                clock[0] = NOW + timedelta(seconds=ttl - 1)
                processor.handle(conn, request_v2(target, processor))
                fresh = self.results(conn)[-1]
                self.assertEqual(fresh.outcome, "cached")
                observed = fresh.content.fetched_at
                self.assertLess(observed - NOW, timedelta(seconds=5))
                self.assertEqual(len(fetcher.calls), 1)
                clock[0] = observed + timedelta(seconds=ttl)
                processor.handle(conn, request_v2(target, processor))
                stale = self.results(conn)[-1]
                self.assertEqual(len(fetcher.calls), 2)
                self.assertEqual(stale.outcome, "fetched")
                self.assertGreaterEqual(stale.content.fetched_at, clock[0])
                conn.execute("DELETE FROM original_fetch_cache")

    def test_non_discovery_and_v1_cache_freshness_are_unchanged(self):
        from tests.unit.test_readable_job_pages import card

        later = NOW + timedelta(hours=2)
        for target, fetcher, make_event in [
            (URL, Fetcher(), lambda processor: request_v2(URL, processor)),
            (self.LEGACY, Fetcher(body=card().encode()), lambda processor: request(self.LEGACY)),
        ]:
            with self.subTest(target=target), self.role_connection("web_reader") as conn:
                clock = [NOW]
                processor = self.make(fetcher, clock)
                processor.handle(conn, make_event(processor))
                fetched, expires = self.expiry(conn, target)
                self.assertEqual(
                    expires - fetched, timedelta(seconds=processor.settings.cache_ttl_seconds)
                )
                clock[0] = later
                processor.handle(conn, make_event(processor))
                self.assertEqual(self.results(conn)[-1].outcome, "cached")
                self.assertEqual(len(fetcher.calls), 1)
                conn.execute("DELETE FROM original_fetch_cache")
