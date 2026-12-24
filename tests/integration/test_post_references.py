"""Synthetic clients exercise owning-schema reference jobs without live sessions."""

import asyncio
from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4
from unittest.mock import patch

from job_watcher.contracts.content import DescriptionRequest, PublicationReference
from job_watcher.contracts.events import EventEnvelope, decode_event
from job_watcher.infrastructure.jobs import JobFailure
from job_watcher.telegram_reader.client import SourceError, TelegramMessage
from job_watcher.telegram_reader.live_repository import initialize_source, ingest_message
from job_watcher.telegram_reader.references import ReferenceProcessor, resolve_pending
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings

NOW = datetime(2026, 11, 3, 8, tzinfo=UTC)
TEXT = "Hiring a C++ engineer. Requirements: C++ experience. Responsibilities: build services. Remote work. Apply to the team."


class Client:
    def __init__(self, messages=None, error=None):
        self.messages = messages if messages is not None else []
        self.error = error
        self.resolves = []
        self.reads = []

    async def resolve_source(self, address):
        self.resolves.append(address)
        if self.error:
            raise self.error
        return -100123

    async def get_messages(self, peer_id, ids):
        self.reads.append((peer_id, ids))
        return self.messages


class PostReferenceDatabaseTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.settings = make_live_settings(
            self, "telegram_reader", reader_enabled=True, content={"enabled": True}
        )
        self.config = self.settings.config
        with self.role_connection("telegram_reader") as conn:
            initialize_source(conn, self.config.sources[0], 100, NOW)
            ingest_message(conn, "allowed", self.message(101), NOW)
            payload = conn.execute(
                "SELECT payload FROM publications WHERE external_id='101'"
            ).fetchone()[0]
            from job_watcher.contracts.live import PublicationV2

            self.parent = PublicationV2.model_validate_json(json.dumps(payload))
            conn.execute("DELETE FROM outbox")

    def message(self, ident=42, **changes):
        values = {
            "id": ident,
            "peer_id": -100123,
            "text": TEXT,
            "publication_url": f"https://t.me/example/{ident}",
            "published_at": NOW,
            "links": [],
        }
        values.update(changes)
        return TelegramMessage(**values)

    def event(self, url="https://t.me/example/42", **changes):
        data = {
            "request_id": uuid4(),
            "publication": PublicationReference.of(self.parent),
            "target_url": url,
        }
        data.update(changes)
        return EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=NOW,
            correlation_id=uuid4(),
            payload=DescriptionRequest(**data),
        )

    def queue(self, event=None, config=None):
        event = event or self.event()
        with self.role_connection("telegram_reader") as conn:
            ReferenceProcessor(config or self.config).handle(conn, event)
        return event

    def resolve(self, client, now=NOW, settings=None):
        return asyncio.run(resolve_pending(settings or self.settings, client, now))

    def results(self):
        with self.role_connection("telegram_reader") as conn:
            return [
                decode_event(bytes(row[0]), "vacancy.description.resolved").payload
                for row in conn.execute(
                    "SELECT body FROM outbox WHERE routing_key='vacancy.description.resolved' ORDER BY created_at,event_id"
                ).fetchall()
            ]

    def test_retained_current_post_is_used_without_message_read_and_with_actual_provenance(self):
        event = self.queue(self.event("https://t.me/EXAMPLE/101"))
        client = Client()
        self.assertEqual(self.resolve(client), 1)
        self.assertEqual(client.reads, [])
        result = self.results()[0]
        self.assertEqual(result.request_id, event.payload.request_id)
        self.assertEqual(result.outcome, "cached")
        self.assertEqual(result.content.origin, "telegram_post")
        self.assertEqual(result.content.source, PublicationReference.of(self.parent))
        self.assertEqual(result.content.parent, event.payload.publication)
        self.assertEqual(result.content.source_url, "https://t.me/example/101")
        self.assertEqual(result.content.quality, "complete")

    def test_historical_reference_uses_specific_ids_without_ingestion_or_cursor_changes(self):
        event = self.queue()
        client = Client([self.message()])
        self.assertEqual(self.resolve(client), 1)
        self.assertEqual(client.reads, [(-100123, [42])])
        result = self.results()[0]
        self.assertEqual(result.outcome, "fetched")
        self.assertEqual(result.content.source.external_id, "42")
        self.assertEqual(result.content.key, "https://t.me/example/42")
        self.assertEqual(result.content.parent, event.payload.publication)
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT baseline_id,history_cursor FROM telegram_source_state"
                ).fetchone(),
                (100, 100),
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM telegram_message_state").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM telegram_reference_snapshots").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='publication.observed'"
                ).fetchone()[0],
                0,
            )

    def test_replay_does_not_emit_or_fetch_twice_and_payload_conflict_is_terminal(self):
        event = self.queue()
        client = Client([self.message()])
        self.resolve(client)
        self.queue(event)
        self.resolve(client)
        self.assertEqual(len(client.reads), 1)
        self.assertEqual(len(self.results()), 1)
        changed = event.model_copy(
            update={
                "payload": event.payload.model_copy(
                    update={"target_url": "https://t.me/example/43"}
                )
            }
        )
        with self.assertRaises(JobFailure) as raised:
            self.queue(changed)
        self.assertTrue(raised.exception.terminal)
        self.assertEqual(raised.exception.code, "telegram_reference_request_conflict")

    def test_unknown_contact_start_and_private_reference_targets_never_call_client(self):
        for url in [
            "https://t.me/unknown/42",
            "https://t.me/example",
            "https://t.me/example?start=42",
            "https://t.me/c/100123/42",
            "https://jobs.example/job",
        ]:
            self.queue(self.event(url))
        client = Client()
        self.resolve(client)
        self.assertEqual(client.resolves, [])
        self.assertEqual(client.reads, [])
        self.assertEqual(len(self.results()), 5)
        self.assertTrue(all(r.outcome == "failed" for r in self.results()))

    def test_disabled_unreviewed_unpinned_and_unbound_sources_do_not_resolve(self):
        variants = [
            self.config.model_copy(
                update={"sources": [self.config.sources[0].model_copy(update={"enabled": False})]}
            ),
            self.config.model_copy(
                update={
                    "sources": [
                        self.config.sources[0].model_copy(update={"collection_reviewed": False})
                    ]
                }
            ),
            self.config.model_copy(
                update={"sources": [self.config.sources[0].model_copy(update={"peer_id": None})]}
            ),
            self.config.model_copy(update={"owner_user_id": None}),
        ]
        for config in variants:
            self.queue(config=config)
        client = Client()
        self.resolve(client)
        self.assertEqual(client.resolves, [])
        self.assertEqual(len(self.results()), 4)

    def test_changed_parent_before_or_during_fetch_cannot_emit_content(self):
        self.queue()
        client = Client([self.message()])
        original = client.get_messages

        async def edited(peer_id, ids):
            with self.role_connection("telegram_reader") as conn:
                ingest_message(
                    conn,
                    "allowed",
                    self.message(101, text="Updated parent", edited_at=NOW + timedelta(seconds=1)),
                    NOW,
                )
            return await original(peer_id, ids)

        client.get_messages = edited
        self.resolve(client)
        self.assertEqual(self.results()[0].error_code, "telegram_reference_stale_parent")
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM telegram_reference_snapshots").fetchone()[0], 0
            )
        self.queue()
        second = Client()
        self.resolve(second)
        self.assertEqual(second.resolves, [])
        self.assertEqual(len(self.results()), 2)

    def test_wrong_target_id_peer_or_resolved_pin_never_persists_body(self):
        for messages in [[self.message(43)], [self.message(peer_id=-100999)]]:
            self.queue()
            self.resolve(Client(messages))
        self.queue()
        client = Client([self.message()])

        async def wrong(address):
            return -100999

        client.resolve_source = wrong
        self.resolve(client)
        self.assertTrue(
            all(r.error_code == "telegram_reference_wrong_target" for r in self.results())
        )
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM telegram_reference_snapshots").fetchone()[0], 0
            )

    def test_restricted_and_ttl_messages_are_refused_before_body_access(self):
        class Restricted:
            id, peer_id = 42, -100123

            def __init__(self, **flags):
                self.__dict__.update(flags)

            @property
            def text(self):
                raise AssertionError("restricted body accessed")

        for raw in [Restricted(noforwards=True), Restricted(ttl_period=60)]:
            self.queue()
            self.resolve(Client([raw]))
        self.assertTrue(
            all(r.error_code == "telegram_reference_restricted" for r in self.results())
        )

    def test_protected_source_and_filtered_empty_response_have_explicit_errors(self):
        self.queue()
        self.resolve(Client(error=SourceError("source_protected", terminal=True)))
        self.queue()
        self.resolve(Client([]))
        self.assertEqual(
            {r.error_code for r in self.results()},
            {"telegram_reference_restricted", "telegram_reference_unavailable_or_restricted"},
        )

    def test_linked_post_returns_all_canonical_candidates_instead_of_summary(self):
        self.queue()
        text = "Hiring C++ engineer. https://jobs.example/jobs/1?utm_source=tg https://jobs.example/jobs/2"
        self.resolve(
            Client(
                [
                    self.message(
                        text=text,
                        links=[
                            "https://jobs.example/jobs/1?utm_source=tg",
                            "https://jobs.example/jobs/2",
                        ],
                    )
                ]
            )
        )
        result = self.results()[0]
        self.assertEqual(result.outcome, "listing")
        self.assertIsNone(result.content)
        self.assertEqual(
            result.links, ["https://jobs.example/jobs/1", "https://jobs.example/jobs/2"]
        )

    def test_short_fragment_and_ambiguous_multiple_have_distinct_safe_outcomes(self):
        self.queue()
        self.resolve(Client([self.message(text="Hiring C++ engineer")]))
        self.assertEqual(self.results()[0].content.quality, "fragment")
        self.queue(self.event(force=True))
        self.resolve(
            Client(
                [self.message(text="Multiple jobs in different teams: C++ and Python developers")]
            )
        )
        self.assertEqual(
            self.results()[-1].error_code, "telegram_reference_multiple_text_uncertain"
        )

    def test_flood_wait_survives_restart_and_respects_shared_source_cooldown(self):
        self.queue()
        self.resolve(Client(error=SourceError("flood_wait", retry_after=121)))
        result = self.results()[0]
        self.assertGreaterEqual(result.retry_after, NOW + timedelta(seconds=121))
        self.assertLess(result.retry_after, NOW + timedelta(seconds=122))
        early = Client([self.message()])
        self.assertEqual(self.resolve(early, NOW + timedelta(seconds=120)), 0)
        self.assertEqual(early.resolves, [])
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT next_retry_at FROM telegram_source_state").fetchone()[0],
                result.retry_after,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT baseline_id,history_cursor FROM telegram_source_state"
                ).fetchone(),
                (100, 100),
            )
        restarted = Client([self.message()])
        self.assertEqual(self.resolve(restarted, result.retry_after), 1)
        self.assertEqual(len(restarted.reads), 1)
        self.assertEqual(self.results()[-1].outcome, "fetched")

    def test_preexisting_source_cooldown_defers_without_spending_attempt(self):
        self.queue()
        with self.role_connection("telegram_reader") as conn:
            conn.execute(
                "UPDATE telegram_source_state SET next_retry_at=%s", (NOW + timedelta(minutes=1),)
            )
        client = Client([self.message()])
        self.resolve(client)
        self.assertEqual(client.resolves, [])
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT attempts,state FROM telegram_reference_jobs").fetchone(),
                (0, "pending"),
            )
        self.assertEqual(self.resolve(client, NOW + timedelta(minutes=1)), 1)

    def test_restart_recovers_expired_lease_without_duplicate_final_event(self):
        self.queue()

        class Interrupted(Client):
            async def get_messages(self, peer_id, ids):
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            self.resolve(Interrupted())
        later = NOW + timedelta(
            seconds=max(
                self.config.lease_seconds,
                self.config.reader_limits.request_timeout_seconds * 2 + 10,
            )
            + 1
        )
        self.assertEqual(self.resolve(Client([self.message()]), later), 1)
        self.assertEqual(len(self.results()), 1)

    def test_failure_attempts_are_bounded_and_too_large_content_is_never_truncated(self):
        settings = self.settings.model_copy(
            update={
                "config": self.config.model_copy(
                    update={
                        "retry": self.config.retry.model_copy(
                            update={"max_attempts": 1, "delays_seconds": []}
                        )
                    }
                )
            }
        )
        self.queue()
        self.resolve(Client(error=SourceError("source_unavailable")), settings=settings)
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT state,attempts FROM telegram_reference_jobs").fetchone(),
                ("failed", 1),
            )
        self.queue()
        self.resolve(Client([self.message(text="x" * 150001)]))
        self.assertEqual(self.results()[-1].error_code, "telegram_reference_too_large")
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM telegram_reference_snapshots").fetchone()[0], 0
            )

    def test_elapsed_read_cannot_complete_after_lease_expiry(self):
        self.queue()
        with patch(
            "job_watcher.telegram_reader.references.monotonic", side_effect=[0, 100], create=True
        ):
            self.assertEqual(self.resolve(Client([self.message()])), 0)
        self.assertEqual(self.results(), [])
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM telegram_reference_snapshots").fetchone()[0], 0
            )

    def test_newer_reference_snapshot_beats_retained_text_and_reversions_get_new_revision(self):
        with self.role_connection("telegram_reader") as conn:
            ingest_message(conn, "allowed", self.message(102), NOW)
            conn.execute("DELETE FROM outbox")
        changed = TEXT + " Updated requirements."
        self.queue(self.event("https://t.me/example/102", force=True))
        self.resolve(
            Client([self.message(102, text=changed, edited_at=NOW + timedelta(seconds=1))]),
            NOW + timedelta(seconds=1),
        )
        self.queue(self.event("https://t.me/example/102"))
        cached_client = Client()
        self.resolve(cached_client, NOW + timedelta(seconds=2))
        self.assertEqual(cached_client.reads, [])
        self.assertEqual(self.results()[-1].content.text, changed)
        self.queue(self.event("https://t.me/example/102", force=True))
        self.resolve(Client([self.message(102)]), NOW + timedelta(seconds=3))
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                [
                    r[0]
                    for r in conn.execute(
                        "SELECT source_revision FROM telegram_reference_snapshots ORDER BY source_revision"
                    ).fetchall()
                ],
                [2, 3],
            )
            self.assertEqual(
                conn.execute(
                    "SELECT source_revision FROM publication_heads WHERE external_id='102'"
                ).fetchone()[0],
                1,
            )

    def test_plain_text_job_links_and_empty_text_are_handled_without_fabricating_description(self):
        self.queue()
        self.resolve(
            Client([self.message(text="Hiring C++ engineer https://jobs.example/jobs/1", links=[])])
        )
        self.assertEqual(self.results()[-1].outcome, "listing")
        self.assertEqual(self.results()[-1].links, ["https://jobs.example/jobs/1"])
        self.queue(self.event(force=True))
        self.resolve(Client([self.message(text="  ")]))
        self.assertEqual(self.results()[-1].error_code, "telegram_reference_empty")

    def test_known_unavailable_target_cannot_reuse_an_older_snapshot(self):
        with self.role_connection("telegram_reader") as conn:
            ingest_message(conn, "allowed", self.message(102), NOW)
            conn.execute("DELETE FROM outbox")
        self.queue(self.event("https://t.me/example/102", force=True))
        self.resolve(Client([self.message(102)]))
        with self.role_connection("telegram_reader") as conn:
            conn.execute(
                "UPDATE telegram_message_state SET unavailable=true WHERE external_id='102'"
            )
        self.queue(self.event("https://t.me/example/102"))
        client = Client([])
        self.resolve(client)
        self.assertEqual(client.reads, [(-100123, [102])])
        self.assertEqual(
            self.results()[-1].error_code, "telegram_reference_unavailable_or_restricted"
        )

    def test_reader_loop_resolves_pending_on_the_same_client(self):
        from job_watcher.telegram_reader.live import run_reader

        self.queue()
        with self.role_connection("telegram_reader") as conn:
            conn.execute("UPDATE telegram_source_state SET last_edit_scan_at=%s", (NOW,))
        stop = asyncio.Event()

        class LoopClient(Client):
            def cooldown_seconds(self):
                return 0

            async def connect(self):
                self.connected = True

            async def incoming_updates(self):
                await asyncio.Event().wait()
                yield None

            async def latest_message_id(self, peer_id):
                return 100

            async def get_messages(self, peer_id, ids):
                messages = await super().get_messages(peer_id, ids)
                stop.set()
                return messages

        client = LoopClient([self.message()])
        with patch("job_watcher.telegram_reader.live.datetime") as clock:
            clock.now.return_value = NOW
            asyncio.run(run_reader(self.settings, client, stop))
        self.assertTrue(client.connected)
        self.assertEqual(client.reads, [(-100123, [42])])
        self.assertEqual(self.results()[0].outcome, "fetched")

    def test_non_ascii_message_id_is_not_a_public_numeric_reference(self):
        self.queue(self.event("https://t.me/example/1٢"))
        client = Client()
        self.resolve(client)
        self.assertEqual(client.resolves, [])
        self.assertEqual(self.results()[0].error_code, "telegram_reference_invalid_target")
