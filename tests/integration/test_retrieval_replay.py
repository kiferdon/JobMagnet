"""Bounded, current-only selective retrieval replay over matcher-owned source requests."""

from datetime import timedelta
import json
from threading import Thread
from uuid import uuid4

from job_watcher.contracts.content import DescriptionResult, PublicationReference
from job_watcher.contracts.events import EventEnvelope
from job_watcher.matcher.live_processor import LiveMatcherProcessor
from tests.integration import test_opportunities as opportunities
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings

NOW = opportunities.NOW
LATER = NOW + timedelta(hours=1)
URL = opportunities.URL
FULL = opportunities.FULL
KIND = "matcher_source_retrieval_replay"
BOT_TABLES = (
    "custom_job_requests",
    "assistant_actions",
    "assistant_tasks",
    "deliveries",
    "digest_runs",
    "digest_schedule_state",
    "live_delivery_snapshots",
    "telegram_bot.",
)


class Recorder:
    """Records every statement so tests can prove what replay reads and writes."""

    def __init__(self, conn):
        self.conn = conn
        self.statements = []

    def execute(self, query, *args, **kwargs):
        self.statements.append(query if isinstance(query, str) else repr(query))
        return self.conn.execute(query, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def writes(self):
        return [
            s
            for s in self.statements
            if s.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}
        ]

    def bot_reads(self):
        return [s for s in self.statements if any(t in s for t in BOT_TABLES)]


class RetrievalReplayTests(ServiceCase):
    POST = opportunities.DiscoveryLifecycleTests.POST

    def setUp(self):
        super().setUp()
        self.config = make_live_settings(
            self, "matcher", content={"enabled": True}, codex={"enabled": True}
        ).config
        self.version = self.config.content.extraction_fingerprint
        self.processor = LiveMatcherProcessor(
            self.config.profiles,
            codex=self.config.codex,
            admission=self.config.admission,
            content=self.config.content,
        )

    post = opportunities.OpportunitiesDatabaseTests.post
    discovery_result = opportunities.DiscoveryLifecycleTests.discovery_result
    apply_result = opportunities.DiscoveryLifecycleTests.apply

    def plan(self, conn, selection, limit=50, now=LATER):
        from job_watcher.matcher.retrieval_replay import plan_retrieval_replay

        return plan_retrieval_replay(conn, selection, limit, now)

    def replay(self, conn, manifest, now=LATER, **kwargs):
        from job_watcher.matcher.retrieval_replay import apply_retrieval_replay

        kwargs.setdefault("current_extraction_version", self.version)
        return apply_retrieval_replay(conn, manifest, now, **kwargs)

    def selection(self, *classes, **extra):
        return dict(
            kind=KIND,
            version=1,
            desired_extraction_version=self.version,
            failure_classes=list(classes),
            **extra,
        )

    def fail_retrieval(self, conn, target, code, *, retry_after=None, stage=None, http_status=None):
        raw = conn.execute(
            "SELECT request_id,payload->'publication' FROM description_requests WHERE target_url=%s ORDER BY updated_at DESC LIMIT 1",
            (target,),
        ).fetchone()
        self.assertIsNotNone(raw, "the source must enqueue its retrieval request")
        result = DescriptionResult(
            request_id=raw[0],
            publication=PublicationReference.model_validate(raw[1]),
            target_url=target,
            outcome="failed",
            error_code=code,
            message="Synthetic retrieval failure.",
            retry_after=retry_after,
            http_status=http_status,
        )
        self.deliver(conn, result)
        return result

    def deliver(self, conn, result):
        self.processor.handle(
            conn,
            EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=result,
            ),
        )

    def requested_events(self, conn):
        return conn.execute(
            "SELECT count(*) FROM outbox WHERE routing_key='vacancy.description.requested'"
        ).fetchone()[0]

    def slots(self, conn):
        return conn.execute(
            "SELECT request_id,state,retrieval_generation FROM description_requests ORDER BY target_url,external_id"
        ).fetchall()

    def entry_for(self, conn, target, external_id="101", failure_class="missing_description"):
        row = conn.execute(
            """SELECT request_id,source_id,external_id,source_revision,source_hash,target_url,
            payload->>'extraction_version',retrieval_generation FROM description_requests
            WHERE target_url=%s AND external_id=%s ORDER BY source_revision DESC LIMIT 1""",
            (target, external_id),
        ).fetchone()
        return dict(
            request_id=str(row[0]),
            source_id=row[1],
            external_id=row[2],
            source_revision=row[3],
            source_hash=row[4],
            target_url=row[5],
            failure_class=failure_class,
            old_extraction_version=row[6],
            retrieval_generation=row[7],
        )

    def test_dry_run_is_read_only_finite_and_selects_only_current_failed_sources(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            self.fail_retrieval(conn, URL, "missing_description")
            other = "https://careers.example.test/jobs/43"
            self.post(conn, text=FULL, external_id="102", application_url=other)
            self.fail_retrieval(conn, other, "access_denied")
            before = (self.slots(conn), self.requested_events(conn))
            recorder = Recorder(conn)
            plan = self.plan(recorder, self.selection("missing_description"))
            json.dumps(plan)
            self.assertEqual(recorder.writes(), [])
            self.assertEqual(recorder.bot_reads(), [])
            self.assertEqual((self.slots(conn), self.requested_events(conn)), before)
            self.assertEqual(plan["mode"], "dry_run")
            self.assertFalse(plan["truncated"])
            self.assertEqual(len(plan["entries"]), 1)
            entry = plan["entries"][0]
            self.assertEqual(entry, self.entry_for(conn, URL))
            self.assertIsNone(entry["old_extraction_version"])
            self.assertEqual(plan["desired_extraction_version"], self.version)
        # The CLI dry run executes inside a READ ONLY transaction; the plan must fit it.
        with self.role_connection("matcher") as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            again = self.plan(conn, self.selection("missing_description"))
            self.assertEqual(again["entries"], plan["entries"])

    def test_apply_enqueues_once_without_notification_and_duplicate_is_noop(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            old = self.fail_retrieval(conn, URL, "missing_description")
            manifest = self.plan(conn, self.selection("missing_description"))
            events = self.requested_events(conn)
            recorder = Recorder(conn)
            applied = self.replay(recorder, manifest)
            self.assertEqual(recorder.bot_reads(), [])
            self.assertEqual(len(applied["applied"]), 1)
            new_id = applied["applied"][0]["new_request_id"]
            self.assertNotEqual(new_id, str(old.request_id))
            state, payload = conn.execute(
                "SELECT state,payload FROM description_requests WHERE target_url=%s", (URL,)
            ).fetchone()
            self.assertEqual(state, "pending")
            self.assertEqual(payload["request_id"], new_id)
            self.assertFalse(payload["notify"])
            self.assertTrue(payload["force"])
            self.assertEqual(self.requested_events(conn), events + 1)
            again = self.replay(conn, manifest)
            self.assertEqual(again["applied"], [])
            self.assertEqual(again["skipped"][0]["reason"], "request_changed")
            self.assertEqual(self.requested_events(conn), events + 1)
            # A late outcome of the replaced request has no effect.
            late = DescriptionResult(
                request_id=old.request_id,
                publication=old.publication,
                target_url=URL,
                outcome="failed",
                error_code="timeout",
            )
            self.deliver(conn, late)
            self.assertEqual(
                conn.execute(
                    "SELECT state,request_id::text FROM description_requests WHERE target_url=%s",
                    (URL,),
                ).fetchone(),
                ("pending", new_id),
            )

    def test_discovery_scope_replay_allocates_new_generation_with_desired_version(self):
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            first = self.discovery_result(conn, pub, [])
            self.apply_result(conn, first)
            plan = self.plan(conn, self.selection("discovery_empty"))
            self.assertEqual(len(plan["entries"]), 1)
            entry = plan["entries"][0]
            self.assertEqual(
                (entry["failure_class"], entry["retrieval_generation"]), ("discovery_empty", 1)
            )
            self.assertEqual(entry["old_extraction_version"], self.version)
            tampered = dict(plan, entries=[dict(entry, old_extraction_version="older-v0")])
            self.assertEqual(self.replay(conn, tampered)["skipped"][0]["reason"], "version_changed")
            result = self.replay(conn, plan)
            self.assertEqual(result["applied"][0]["retrieval_generation"], 2)
            self.assertEqual(
                conn.execute("SELECT generation FROM link_discovery_heads").fetchone()[0], 2
            )
            payload, generation = conn.execute(
                "SELECT payload,retrieval_generation FROM description_requests WHERE target_url=%s",
                (self.POST,),
            ).fetchone()
            self.assertEqual(generation, 2)
            self.assertEqual(payload["extraction_version"], self.version)
            self.assertFalse(payload["notify"])
            schema = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='vacancy.description.requested' ORDER BY created_at DESC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(json.loads(bytes(schema))["schema_version"], 2)
            # The earlier generation's late outcome cannot install a new snapshot.
            self.apply_result(conn, first)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM link_discovery_snapshots").fetchone()[0], 1
            )
            self.assertEqual(self.replay(conn, plan)["applied"], [])

    def test_source_edit_and_removal_between_preview_and_apply_are_skipped(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            self.fail_retrieval(conn, URL, "missing_description")
            edited = self.plan(conn, self.selection("missing_description"))
            self.post(conn, text=FULL + " Edited.", source_revision=2)
            events = self.requested_events(conn)
            result = self.replay(conn, edited)
            self.assertEqual(result["applied"], [])
            self.assertEqual(result["skipped"][0]["reason"], "not_current")
            self.assertEqual(self.requested_events(conn), events)

        with self.role_connection("matcher") as conn:
            kept = "https://careers.example.test/jobs/99"
            removed = "https://careers.example.test/jobs/77"
            self.post(
                conn,
                external_id="200",
                application_url=None,
                candidate_urls=[removed, kept],
                text="Job digest: C++ developer roles",
            )
            self.fail_retrieval(conn, removed, "render_required")
            plan = self.plan(conn, self.selection("render_required"))
            self.assertEqual(len(plan["entries"]), 1)
            self.post(
                conn,
                external_id="200",
                source_revision=2,
                application_url=None,
                candidate_urls=[kept],
                text="Only this job remains",
            )
            events = self.requested_events(conn)
            result = self.replay(conn, plan)
            self.assertEqual(result["applied"], [])
            self.assertEqual(result["skipped"][0]["reason"], "not_current")
            self.assertEqual(self.requested_events(conn), events)

    def test_scheduled_retry_and_another_active_source_are_not_replayed(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            self.fail_retrieval(conn, URL, "timeout", retry_after=NOW + timedelta(minutes=5))
            self.assertEqual(self.plan(conn, self.selection("timeout"))["entries"], [])
            crafted = dict(
                self.selection("timeout"),
                entries=[self.entry_for(conn, URL, failure_class="timeout")],
            )
            events = self.requested_events(conn)
            result = self.replay(conn, crafted)
            self.assertEqual(result["skipped"][0]["reason"], "retry_scheduled")
            self.assertEqual(self.requested_events(conn), events)

        with self.role_connection("matcher") as conn:
            other = "https://careers.example.test/jobs/55"
            self.post(conn, text=FULL, external_id="301", application_url=other)
            self.fail_retrieval(conn, other, "missing_description")
            second = self.post(
                conn,
                text=FULL + " Another channel.",
                source_id="allowed",
                external_id="302",
                publication_url="https://t.me/example/302",
                application_url=other,
            )
            # Another current source owns an in-flight fetch of the same target
            # (e.g. its own explicit reprocess) through the normal request path.
            from job_watcher.matcher.content_repository import request_description

            vacancy_id, revision, content_hash = conn.execute(
                "SELECT vacancy_id,source_revision,content_hash FROM observations WHERE source_id=%s AND external_id='302'",
                (second.source_id,),
            ).fetchone()
            reference = PublicationReference(
                source_id=second.source_id,
                external_id="302",
                source_revision=revision,
                content_hash=content_hash,
            )
            request_description(conn, reference, vacancy_id, other, NOW, force=True)
            active = conn.execute(
                "SELECT count(*) FROM description_requests WHERE target_url=%s AND state='pending'",
                (other,),
            ).fetchone()[0]
            self.assertEqual(active, 1, "the second source must own the active fetch")
            plan = self.plan(conn, self.selection("missing_description"))
            self.assertEqual(plan["entries"], [])
            self.assertEqual(plan["skipped"][0]["reason"], "active_elsewhere")
            crafted = dict(
                self.selection("missing_description"),
                entries=[self.entry_for(conn, other, external_id="301")],
            )
            events = self.requested_events(conn)
            self.assertEqual(self.replay(conn, crafted)["skipped"][0]["reason"], "active_elsewhere")
            self.assertEqual(self.requested_events(conn), events)

    def test_concurrent_apply_enqueues_once(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            self.fail_retrieval(conn, URL, "partial_response")
            manifest = self.plan(conn, self.selection("partial_response"))
            events = self.requested_events(conn)
        outcome = {}
        with self.role_connection("matcher") as first, self.role_connection("matcher") as second:
            self.assertEqual(len(self.replay(first, manifest)["applied"]), 1)
            thread = Thread(target=lambda: outcome.update(result=self.replay(second, manifest)))
            thread.start()
            thread.join(0.5)
            self.assertTrue(thread.is_alive(), "the second apply must wait for the slot lock")
            first.commit()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            second.commit()
        self.assertEqual(outcome["result"]["applied"], [])
        self.assertEqual(outcome["result"]["skipped"][0]["reason"], "request_changed")
        with self.role_connection("matcher") as conn:
            self.assertEqual(self.requested_events(conn), events + 1)

    def test_custom_owner_and_tampered_references_are_rejected_without_bot_queries(self):
        from job_watcher.matcher.retrieval_replay import apply_retrieval_replay

        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            self.fail_retrieval(conn, URL, "missing_description")
            valid = self.entry_for(conn, URL)
            before = (self.slots(conn), self.requested_events(conn))
            recorder = Recorder(conn)
            rejected = [
                dict(self.selection("missing_description"), owner_id="owner-1"),
                dict(self.selection("missing_description"), kind="custom_description_replay"),
                dict(self.selection("missing_description"), route="custom.description.requested"),
                dict(
                    self.selection("missing_description"),
                    entries=[valid, dict(valid, source_id="custom:owner-1")],
                ),
                dict(
                    self.selection("missing_description"),
                    entries=[valid, dict(valid, external_id="custom:" + str(uuid4()))],
                ),
                dict(
                    self.selection("missing_description"),
                    entries=[valid, dict(valid, owner_id="owner-1")],
                ),
                dict(
                    self.selection("missing_description"),
                    entries=[valid, dict(valid, route="custom.description.requested")],
                ),
                dict(
                    self.selection("missing_description"),
                    entries=[dict(valid, failure_class="timeout")],
                ),
            ]
            for manifest in rejected:
                with self.subTest(manifest=manifest):
                    with self.assertRaises(ValueError):
                        self.plan(recorder, manifest)
                    with self.assertRaises(ValueError):
                        apply_retrieval_replay(
                            recorder, manifest, LATER, current_extraction_version=self.version
                        )
            # Shape-valid but unknown/custom request identities resolve to nothing.
            custom_id = dict(valid, request_id=str(uuid4()))
            custom_target = dict(valid, target_url="https://owner.example.test/jobs/custom")
            manifest = dict(
                self.selection("missing_description"), entries=[custom_id, custom_target]
            )
            planned = self.plan(recorder, manifest)
            self.assertEqual(planned["entries"], [])
            self.assertEqual(
                [s["reason"] for s in planned["skipped"]],
                ["request_changed", "unknown_reference"],
            )
            applied = apply_retrieval_replay(
                recorder, manifest, LATER, current_extraction_version=self.version
            )
            self.assertEqual(applied["applied"], [])
            self.assertEqual(
                [s["reason"] for s in applied["skipped"]],
                ["request_changed", "unknown_reference"],
            )
            self.assertEqual(recorder.bot_reads(), [])
            self.assertEqual((self.slots(conn), self.requested_events(conn)), before)

    def test_limits_and_deployed_version_are_enforced(self):
        with self.role_connection("matcher") as conn:
            for index in range(3):
                target = f"https://careers.example.test/jobs/{60 + index}"
                self.post(conn, text=FULL, external_id=str(400 + index), application_url=target)
                self.fail_retrieval(conn, target, "missing_description")
            for limit in [0, 201, True, "5"]:
                with self.subTest(limit=limit), self.assertRaises(ValueError):
                    self.plan(conn, self.selection("missing_description"), limit=limit)
            plan = self.plan(conn, self.selection("missing_description"), limit=2)
            self.assertEqual((len(plan["entries"]), plan["truncated"]), (2, True))
            full = self.plan(conn, self.selection("missing_description"), limit=3)
            events = self.requested_events(conn)
            with self.assertRaises(ValueError):
                self.replay(conn, full, limit=2)
            with self.assertRaises(ValueError):
                self.replay(conn, full, current_extraction_version="another-version")
            with self.assertRaises(ValueError):
                self.replay(conn, self.selection("missing_description"))
            self.assertEqual(self.requested_events(conn), events)
            self.assertEqual(len(self.replay(conn, plan)["applied"]), 2)

    def test_access_blocked_failures_are_never_replayed(self):
        cases = [
            ("access_denied", 403),
            ("login_required", 401),
            ("challenge_required", None),
            ("http_error", 403),
            ("render_required", None),
            ("unsupported_extraction", None),
        ]
        classes = [code for code, _ in cases]
        with self.role_connection("matcher") as conn:
            for index, (code, status) in enumerate(cases):
                target = f"https://careers.example.test/jobs/{80 + index}"
                self.post(conn, text=FULL, external_id=str(500 + index), application_url=target)
                self.fail_retrieval(conn, target, code, http_status=status)
            plan = self.plan(conn, self.selection(*classes))
            self.assertEqual(
                sorted(e["failure_class"] for e in plan["entries"]),
                ["render_required", "unsupported_extraction"],
            )
            self.assertEqual(
                sorted((s["entry"]["failure_class"], s["reason"]) for s in plan["skipped"]),
                [
                    ("access_denied", "access_blocked"),
                    ("challenge_required", "access_blocked"),
                    ("http_error", "access_blocked"),
                    ("login_required", "access_blocked"),
                ],
            )
            events = self.requested_events(conn)
            denied = self.entry_for(
                conn, "https://careers.example.test/jobs/80", "500", "access_denied"
            )
            blocked_status = self.entry_for(
                conn, "https://careers.example.test/jobs/83", "503", "http_error"
            )
            tampered = [
                # Explicitly selected access-blocked class.
                dict(self.selection(*classes), entries=[*plan["entries"], denied]),
                # Blocked row relabelled as a selectable class.
                dict(
                    self.selection(*classes),
                    entries=[*plan["entries"], dict(denied, failure_class="render_required")],
                ),
                # 403-derived failure under a generic code (999 already maps to access_denied).
                dict(self.selection(*classes), entries=[blocked_status]),
            ]
            for manifest in tampered:
                with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                    self.replay(conn, manifest)
            self.assertEqual(self.requested_events(conn), events)
            applied = self.replay(conn, plan)
            self.assertEqual(
                sorted(a["entry"]["failure_class"] for a in applied["applied"]),
                ["render_required", "unsupported_extraction"],
            )
            self.assertEqual(self.requested_events(conn), events + 2)
