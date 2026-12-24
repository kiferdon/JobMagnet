"""Isolated PostgreSQL acceptance of the durable render queue (fake gateway only)."""

from datetime import timedelta
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
from types import SimpleNamespace
from uuid import uuid4

import psycopg

from job_watcher.config_content import ContentSettings
from job_watcher.contracts.content import CustomDescriptionRequest
from job_watcher.contracts.events import EventEnvelope, decode_event
from job_watcher.contracts.rendering import RenderCounters, RenderResultV1
from job_watcher.web_reader.original_processor import CustomOriginalProcessor, OriginalProcessor
from job_watcher.web_reader.render_worker import (
    RenderWorker,
    attempt_request_id,
    provenance,
)
from tests.integration.support import ServiceCase
from tests.integration.test_original_processor import (
    JS_SHELL,
    NOW,
    SHELL_URL,
    Fetcher,
    request,
    request_v2,
)

MARKER = "SYNTHETIC-DOM-MARKER-7f3a"
RENDERED = (
    "<html><head><title>Engineer</title>"
    '<script type="application/ld+json">'
    + json.dumps(
        {
            "@type": "JobPosting",
            "title": "Synthetic Games Engineer",
            "description": "<p>Build synthetic games for a fictional studio. " + MARKER + "</p>",
        }
    )
    + "</script></head><body><div id='app'><h1>Synthetic Games Engineer</h1></div></body></html>"
)
IDENTITY = {
    "image_digest": "sha256:" + "a" * 64,
    "chromium_version": "140.0.7339.16",
    "driver_version": "b" * 64,
    "seccomp_profile_sha256": "c" * 64,
}


def result_for(render_request, status="rendered", dom=RENDERED, final_url=None, **values):
    rendered = status == "rendered"
    data = dict(
        request_id=render_request.request_id,
        status=status,
        final_url=final_url or render_request.url,
        http_status=200,
        dom=dom if rendered else None,
        dom_sha256=sha256(dom.encode()).hexdigest() if rendered else None,
        counters={"requests": 4, "wire_bytes": 10, "decoded_bytes": 20, "denied": 0, "outbound": 4},
        sandbox_verified=rendered,
        renderer=IDENTITY,
        request_log_sha256="d" * 64,
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=2),
    )
    data.update(values)
    return RenderResultV1.model_validate_json(json.dumps(data, default=str))


class FakeClient:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def render(self, render_request):
        self.requests.append(render_request)
        outcome = self.outcomes.pop(0)
        return outcome(render_request) if callable(outcome) else outcome


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class RenderQueueTests(ServiceCase):
    def content(self, **rendering):
        values = {"enabled": True, "secret_file": "/nonexistent"}
        values.update(rendering)
        return ContentSettings.model_validate_json(
            json.dumps({"enabled": True, "host_interval_seconds": 0, "rendering": values})
        )

    def processor(self, content, body=JS_SHELL):
        self.fetcher = Fetcher(body=body, attempts=1)
        return OriginalProcessor(content, fetcher=self.fetcher, clock=lambda: NOW)

    def worker(self, content, client, clock):
        settings = self.settings("web_reader")
        return RenderWorker(
            SimpleNamespace(database=settings.database, config=SimpleNamespace(content=content)),
            client=client,
            clock=clock,
        )

    def results(self, conn, route="vacancy.description.resolved"):
        return [
            decode_event(bytes(body), route).payload
            for (body,) in conn.execute(
                "SELECT body FROM outbox WHERE routing_key=%s ORDER BY created_at,event_id",
                (route,),
            )
        ]

    def queue_shell(self, content, event=None):
        processor = self.processor(content)
        event = event or request_v2(SHELL_URL, processor)
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, event)
        return processor, event

    def test_disabled_rendering_keeps_render_required_final_and_queue_empty(self):
        processor, _ = self.queue_shell(ContentSettings(enabled=True, host_interval_seconds=0))
        with self.role_connection("web_reader") as conn:
            [value] = self.results(conn)
            self.assertEqual((value.error_code, value.retry_after), ("render_required", None))
            self.assertEqual(conn.execute("SELECT count(*) FROM render_jobs").fetchone()[0], 0)

    def test_allowlist_excludes_other_hosts(self):
        self.queue_shell(self.content(allowed_hosts=["other.example.org"]))
        with self.role_connection("web_reader") as conn:
            [value] = self.results(conn)
            self.assertEqual(value.error_code, "render_required")
            self.assertEqual(conn.execute("SELECT count(*) FROM render_jobs").fetchone()[0], 0)

    def test_shell_is_queued_once_rendered_and_extracted_unchanged(self):
        content = self.content(allowed_hosts=["studio.example.org"])
        processor, event = self.queue_shell(content)
        with self.role_connection("web_reader") as conn:
            [interim] = self.results(conn)
            self.assertEqual(interim.error_code, "render_queued")
            self.assertIsNotNone(interim.retry_after)
            self.assertEqual(interim.diagnostic_stage, "extraction")
            # A redelivered request while the render is pending does not refetch.
            processor.handle(conn, event)
            self.assertEqual(len(self.fetcher.calls), 1)
            self.assertEqual(len(self.results(conn)), 1)
        clock = Clock(NOW + timedelta(seconds=1))
        client = FakeClient(result_for)
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            self.assertTrue(self.worker(content, client, clock).run_once())
        self.assertNotIn(MARKER, output.getvalue())
        [sent] = client.requests
        self.assertEqual(sent.url, SHELL_URL)
        self.assertEqual(sent.budgets.max_requests, 50)
        with self.role_connection("web_reader") as conn:
            interim, final = self.results(conn)
            self.assertEqual(final.outcome, "fetched")
            self.assertIsNone(final.retry_after)
            self.assertEqual(final.content.key, SHELL_URL)
            self.assertEqual(final.content.adapter, "rendered_jsonld")
            self.assertIn("Build synthetic games for a fictional studio.", final.content.text)
            self.assertEqual(final.extraction_version, content.extraction_fingerprint)
            record = provenance(conn, event.payload.request_id)
            self.assertEqual(record["state"], "completed")
            self.assertEqual(record["retrieval_method"], "rendered")
            self.assertEqual(record["dom_sha256"], sha256(RENDERED.encode()).hexdigest())
            self.assertEqual(record["renderer"]["chromium_version"], "140.0.7339.16")
            self.assertEqual(record["request_log_sha256"], "d" * 64)
            self.assertEqual(record["counters"]["requests"], 4)
            cached = conn.execute("SELECT url FROM original_fetch_cache").fetchall()
            self.assertEqual(cached, [(SHELL_URL,)])
            # The finished request is final: a redelivery is a no-op.
            processor.handle(conn, event)
            self.assertEqual(len(self.results(conn)), 2)
            self.assertNotIn(MARKER, json.dumps(record))

    def test_only_one_global_slot_and_host_reservation(self):
        content = self.content()
        self.queue_shell(content)
        second = Fetcher(body=JS_SHELL)
        processor = OriginalProcessor(content, fetcher=second, clock=lambda: NOW)
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request_v2("https://other.example.org/jobs/7", processor))
        worker = self.worker(content, FakeClient(), Clock(NOW + timedelta(seconds=1)))
        with self.role_connection("web_reader") as conn:
            claim = worker.claim(conn, NOW + timedelta(seconds=1))
            self.assertIsNotNone(claim)
            self.assertIsNone(worker.claim(conn, NOW + timedelta(seconds=2)))
            reserved = conn.execute(
                "SELECT next_request_at FROM original_host_state WHERE host=%s", (claim.host,)
            ).fetchone()[0]
            self.assertEqual(reserved, claim.reserved_until)
            with self.assertRaises(psycopg.errors.UniqueViolation), conn.transaction():
                conn.execute(
                    "UPDATE render_jobs SET state='leased',lease_token=%s,lease_expires_at=%s "
                    "WHERE state='pending'",
                    (uuid4(), NOW + timedelta(minutes=5)),
                )

    def test_host_cooldown_is_consulted_and_written_back(self):
        content = self.content()
        self.queue_shell(content)
        with self.role_connection("web_reader") as conn:
            conn.execute(
                "UPDATE original_host_state SET next_request_at=%s WHERE host=%s",
                (NOW + timedelta(minutes=10), "studio.example.org"),
            )
        client = FakeClient(
            lambda r: result_for(
                r,
                "render_incomplete",
                host_cooldowns=[
                    {
                        "host": "cdn.example.org",
                        "retry_at": (NOW + timedelta(minutes=3)).isoformat(),
                    }
                ],
            )
        )
        worker = self.worker(content, client, Clock(NOW + timedelta(seconds=1)))
        self.assertFalse(worker.run_once())
        worker.clock = Clock(NOW + timedelta(minutes=11))
        self.assertTrue(worker.run_once())
        with self.role_connection("web_reader") as conn:
            rows = dict(conn.execute("SELECT host,next_request_at FROM original_host_state"))
            self.assertEqual(rows["cdn.example.org"], NOW + timedelta(minutes=3))
            self.assertEqual(rows["studio.example.org"], NOW + timedelta(minutes=11))
            interim, final = self.results(conn)
            self.assertEqual((final.error_code, final.retry_after), ("render_incomplete", None))
            self.assertIn("not accepted", final.message)

    def test_transient_failures_retry_with_backoff_then_name_the_failure(self):
        content = self.content(max_attempts=2)
        _, event = self.queue_shell(content)
        unavailable = lambda r: result_for(r, "renderer_unavailable")  # noqa: E731
        busy = lambda r: result_for(r, "render_busy")  # noqa: E731
        client = FakeClient(busy, unavailable, unavailable)
        clock = Clock(NOW + timedelta(seconds=1))
        worker = self.worker(content, client, clock)
        self.assertTrue(worker.run_once())
        with self.role_connection("web_reader") as conn:
            state = conn.execute(
                "SELECT state,attempt_count,next_attempt_at FROM render_jobs"
            ).fetchone()
            self.assertEqual(state, ("pending", 0, clock.now + timedelta(seconds=5)))
        clock.now += timedelta(seconds=10)
        self.assertTrue(worker.run_once())
        with self.role_connection("web_reader") as conn:
            state = conn.execute(
                "SELECT state,attempt_count,next_attempt_at,last_error_code FROM render_jobs"
            ).fetchone()
            self.assertEqual(
                state,
                ("pending", 1, clock.now + timedelta(seconds=30), "renderer_unavailable"),
            )
            self.assertEqual(len(self.results(conn)), 1)
        self.assertFalse(worker.run_once())
        clock.now += timedelta(seconds=31)
        self.assertTrue(worker.run_once())
        # One idempotency key per attempt: a busy gateway did not consume attempt 1,
        # so its retry reuses that key; attempt 2 is a fresh render.
        with self.role_connection("web_reader") as conn:
            [render_id] = conn.execute("SELECT render_id FROM render_jobs").fetchone()
        self.assertEqual(
            [r.request_id for r in client.requests],
            [attempt_request_id(render_id, n) for n in (1, 1, 2)],
        )
        with self.role_connection("web_reader") as conn:
            interim, final = self.results(conn)
            self.assertEqual(final.error_code, "renderer_unavailable")
            self.assertIsNone(final.retry_after)
            self.assertEqual(conn.execute("SELECT state FROM render_jobs").fetchone()[0], "failed")

    def test_lease_expiry_recovers_and_stale_results_are_ignored(self):
        content = self.content(max_attempts=2)
        _, event = self.queue_shell(content)
        clock = Clock(NOW + timedelta(seconds=1))
        worker = self.worker(content, FakeClient(), clock)
        with self.role_connection("web_reader") as conn:
            first = worker.claim(conn, clock.now)
        # The worker crashed mid-render; after the lease the job is retried.
        clock.now += timedelta(seconds=worker.lease_seconds + 1)
        with self.role_connection("web_reader") as conn:
            conn.execute("UPDATE original_host_state SET next_request_at=%s", (clock.now,))
            second = worker.claim(conn, clock.now)
            self.assertEqual((second.request_id, second.attempt), (first.request_id, 2))
            self.assertFalse(worker.finish(conn, first, result_for_claim(first), clock.now))
            self.assertEqual(len(self.results(conn)), 1)
        clock.now += timedelta(seconds=worker.lease_seconds + 1)
        with self.role_connection("web_reader") as conn:
            self.assertIsNone(worker.claim(conn, clock.now))
            interim, final = self.results(conn)
            self.assertEqual(final.error_code, "render_lease_expired")

    def test_rendered_pages_must_be_one_exact_job_with_requested_identity(self):
        cases = [
            ({"dom": "<html><body><div id='app'></div></body></html>"}, "missing_description"),
            ({"final_url": "https://studio.example.org/job/other"}, "render_identity_mismatch"),
        ]
        for values, code in cases:
            with self.subTest(code=code):
                content = self.content()
                with self.role_connection("web_reader") as conn:
                    conn.execute("DELETE FROM render_jobs")
                    conn.execute("DELETE FROM original_host_state")
                _, event = self.queue_shell(content)
                worker = self.worker(
                    content,
                    FakeClient(lambda r, v=values: result_for(r, **v)),
                    Clock(NOW + timedelta(seconds=1)),
                )
                self.assertTrue(worker.run_once())
                with self.role_connection("web_reader") as conn:
                    final = self.results(conn)[-1]
                    self.assertEqual((final.outcome, final.error_code), ("failed", code))
                    self.assertEqual(
                        conn.execute("SELECT count(*) FROM original_fetch_cache").fetchone()[0], 0
                    )

    def test_final_outcome_supersedes_pending_render(self):
        content = self.content()
        processor, event = self.queue_shell(content)
        disabled = OriginalProcessor(
            ContentSettings(enabled=True, host_interval_seconds=0),
            fetcher=Fetcher(body=JS_SHELL),
            clock=lambda: NOW + timedelta(hours=1),
        )
        with self.role_connection("web_reader") as conn:
            disabled.handle(conn, event)
            self.assertEqual(self.results(conn)[-1].error_code, "render_required")
        client = FakeClient(result_for)
        self.assertFalse(self.worker(content, client, Clock(NOW + timedelta(hours=2))).run_once())
        self.assertEqual(client.requests, [])
        with self.role_connection("web_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT state,last_error_code FROM render_jobs").fetchone(),
                ("completed", "superseded"),
            )
            self.assertEqual(len(self.results(conn)), 2)

    def test_owner_custom_requests_share_the_queue(self):
        content = self.content()
        custom = CustomOriginalProcessor(content, fetcher=Fetcher(body=JS_SHELL), clock=lambda: NOW)
        event = EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=NOW,
            correlation_id=uuid4(),
            payload=CustomDescriptionRequest(
                request_id=uuid4(), owner_id="owner", target_url=SHELL_URL
            ),
        )
        with self.role_connection("web_reader") as conn:
            custom.handle(conn, event)
        self.assertTrue(
            self.worker(
                content, FakeClient(result_for), Clock(NOW + timedelta(seconds=1))
            ).run_once()
        )
        with self.role_connection("web_reader") as conn:
            interim, final = self.results(conn, "custom.description.resolved")
            self.assertEqual(interim.error_code, "render_queued")
            self.assertEqual(final.outcome, "fetched")
            self.assertEqual(final.owner_id, "owner")
            self.assertIsNone(final.content.source)

    def test_v1_request_also_queues(self):
        content = self.content()
        processor = self.processor(content)
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request(SHELL_URL))
            [value] = self.results(conn)
            self.assertEqual(value.error_code, "render_queued")
            self.assertNotIn("diagnostic_stage", value.model_dump())


def result_for_claim(claim):
    return RenderResultV1(
        request_id=claim.render_id,
        status="renderer_timeout",
        counters=RenderCounters(requests=0, wire_bytes=0, decoded_bytes=0, denied=0, outbound=0),
        started_at=NOW,
        finished_at=NOW,
    )
