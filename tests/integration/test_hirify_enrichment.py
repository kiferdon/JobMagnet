from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings

NOW = datetime(2026, 10, 27, 6, tzinfo=UTC)
URL = "https://hirify.me/jobs/123-systems-engineer"


class HirifyEnrichmentTests(ServiceCase):
    def test_observing_existing_cooldown_does_not_extend_it(self):
        from job_watcher.infrastructure.jobs import JobFailure
        from job_watcher.web_reader.hirify_processor import HirifyProcessor

        settings = make_live_settings(
            self, "web_reader", hirify_enabled=True, hirify_credentials_file="/unused/key"
        )
        processor = HirifyProcessor(settings, object())
        until = NOW + timedelta(seconds=2)
        with self.role_connection("web_reader") as conn:
            conn.execute(
                "UPDATE hirify_api_state SET next_request_at=%s,last_error_code='hirify_rate_limited' WHERE singleton",
                (until,),
            )
            processor.record_failure(
                conn,
                JobFailure("hirify_cooldown", reset_at=until, defer=True),
                NOW + timedelta(seconds=1),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT next_request_at,last_error_code FROM hirify_api_state"
                ).fetchone(),
                (until, "hirify_rate_limited"),
            )

    def test_account_state_uses_actual_read_quota_and_counts_each_data_request(self):
        from job_watcher.web_reader.hirify_processor import HirifyProcessor
        from tests.unit.test_hirify_normalization import vacancy

        class Client:
            last_meta = {
                "charged": False,
                "quota": {"action": "vacancy_opens", "used": 7, "remaining": 993, "limit": 1000},
            }

            def request(self, method, path, **kwargs):
                return {
                    "quota": {
                        "read": {"used": 7, "remaining": 993},
                        "requests": {"used": 20, "remaining": 4980},
                    }
                }

            def read_vacancy(self, ident):
                return vacancy()

        with self.role_connection("telegram_reader") as conn:
            self.ingest(conn)
            request = self.request(conn)
        settings = make_live_settings(
            self, "web_reader", hirify_enabled=True, hirify_credentials_file="/unused/key"
        )
        with self.role_connection("web_reader") as conn:
            HirifyProcessor(settings, Client()).handle(conn, request)
            quota = conn.execute("SELECT account->'quota' FROM hirify_api_state").fetchone()[0]
            self.assertEqual((quota["read"]["used"], quota["read"]["remaining"]), (7, 993))
            self.assertEqual(
                (quota["requests"]["used"], quota["requests"]["remaining"]), (21, 4979)
            )

    def test_retained_cursor_does_not_chase_new_enriched_revisions(self):
        from job_watcher.telegram_reader.enrichment import request_retained, apply_enrichment

        settings = make_live_settings(self, "telegram_reader", reader_enabled=True)
        with self.role_connection("telegram_reader") as conn:
            self.ingest(conn)
            conn.execute("DELETE FROM outbox WHERE routing_key='publication.enrichment.requested'")
            first = request_retained(conn, settings.config, limit=1)
            request = self.request(conn)
            apply_enrichment(conn, self.response(request), NOW)
            following = request_retained(conn, settings.config, limit=1, after=first["next_after"])
            self.assertTrue(following["complete"])
            self.assertEqual(following["requested"], 0)
            self.assertEqual(request_retained(conn, settings.config, limit=1)["requested"], 0)

    def test_unknown_auth_error_stops_other_jobs_until_operator_reset(self):
        from job_watcher.web_reader.hirify_processor import HirifyProcessor
        from job_watcher.web_reader.hirify_api import HirifyError

        settings = make_live_settings(
            self, "web_reader", hirify_enabled=True, hirify_credentials_file="/unused/key"
        )
        processor = HirifyProcessor(settings, object())
        with self.role_connection("web_reader") as conn:
            processor.record_failure(conn, HirifyError("hirify_api_unavailable", status=403), NOW)
            self.assertEqual(
                conn.execute("SELECT blocked_code FROM hirify_api_state").fetchone()[0],
                "hirify_api_unavailable",
            )

    def test_retained_repair_queues_once_without_changing_heads_or_baselines(self):
        from job_watcher.telegram_reader.enrichment import request_retained

        settings = make_live_settings(self, "telegram_reader", reader_enabled=True)
        with self.role_connection("telegram_reader") as conn:
            self.ingest(conn)
            conn.execute("DELETE FROM outbox WHERE routing_key='publication.enrichment.requested'")
            self.assertEqual(request_retained(conn, settings.config, limit=100)["requested"], 1)
            self.assertEqual(request_retained(conn, settings.config, limit=100)["requested"], 0)
            self.assertEqual(
                conn.execute("SELECT source_revision FROM publication_heads").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute(
                    "SELECT baseline_id,history_cursor FROM telegram_source_state"
                ).fetchone(),
                (100, 100),
            )

    def ingest(self, conn, text="Short teaser", edited_at=None):
        from job_watcher.telegram_reader.client import TelegramMessage
        from job_watcher.telegram_reader.live_repository import initialize_source, ingest_message

        settings = make_live_settings(self, "telegram_reader", reader_enabled=True)
        initialize_source(conn, settings.config.sources[0], 100, NOW)
        return ingest_message(
            conn,
            "allowed",
            TelegramMessage(
                id=101,
                peer_id=-100123,
                text=text,
                links=[URL],
                edited_at=edited_at,
            ),
            NOW,
            authoritative=True,
        )

    def request(self, conn):
        from job_watcher.contracts.events import decode_event

        body = conn.execute(
            "SELECT body FROM outbox WHERE routing_key='publication.enrichment.requested' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()[0]
        return decode_event(bytes(body), "publication.enrichment.requested")

    def response(self, request):
        from job_watcher.contracts.live import PublicationV2
        from job_watcher.contracts.events import EventEnvelopeV2

        data = request.payload.model_dump(mode="json")
        data.update(
            text="Role: C++ engineer\nSkills: C++\nFull job description.",
            application_url=URL,
            content_hash=None,
        )
        return EventEnvelopeV2(
            event_id=uuid4(),
            schema_version=2,
            correlation_id=request.correlation_id,
            occurred_at=NOW,
            payload=PublicationV2.model_validate_json(json.dumps(data)),
        )

    def test_enrichment_updates_same_publication_and_rescan_does_not_erase_it(self):
        from job_watcher.telegram_reader.enrichment import apply_enrichment

        with self.role_connection("telegram_reader") as conn:
            self.ingest(conn)
            request = self.request(conn)
            self.assertTrue(apply_enrichment(conn, self.response(request), NOW))
            self.assertFalse(apply_enrichment(conn, self.response(request), NOW))
            self.ingest(conn)
            self.assertEqual(
                conn.execute("SELECT source_revision FROM publication_heads").fetchone()[0], 2
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 2)
            self.assertEqual(
                conn.execute("SELECT history_cursor FROM telegram_source_state").fetchone()[0], 100
            )
            self.ingest(conn, "Edited teaser", NOW + timedelta(minutes=1))
            self.assertEqual(
                conn.execute("SELECT source_revision FROM publication_heads").fetchone()[0], 3
            )
            self.assertFalse(apply_enrichment(conn, self.response(request), NOW))

    def test_api_failure_has_durable_retry_and_account_wide_cooldown(self):
        from job_watcher.contracts.events import encode_event
        from job_watcher.infrastructure.inbox import persist_input
        from job_watcher.infrastructure.jobs import run_job_once
        from job_watcher.web_reader.hirify_processor import HirifyProcessor
        from job_watcher.web_reader.hirify_api import HirifyError

        with self.role_connection("telegram_reader") as conn:
            self.ingest(conn)
            request = self.request(conn)
        settings = make_live_settings(
            self, "web_reader", hirify_enabled=True, hirify_credentials_file="/unused/synthetic-key"
        )

        class Client:
            def request(self, method, path, **kwargs):
                raise HirifyError("hirify_rate_limited", status=429, retry_after=900)

        processor = HirifyProcessor(settings, Client())
        with self.role_connection("web_reader") as conn:
            persist_input(
                conn, "web_reader", "publication.enrichment.requested", encode_event(request)
            )
            # Keep queue availability on the synthetic clock instead of the
            # database wall clock, which eventually passes this fixed fixture.
            conn.execute("UPDATE jobs SET next_attempt_at=%s", (NOW,))
        self.assertTrue(
            run_job_once(
                settings,
                processor.handle,
                lambda: NOW + timedelta(days=1),
                on_failure=processor.record_failure,
            )
        )
        with self.role_connection("web_reader") as conn:
            job = conn.execute("SELECT state,next_attempt_at,last_error_code FROM jobs").fetchone()
            self.assertEqual(
                job, ("pending", NOW + timedelta(days=1, seconds=900), "hirify_rate_limited")
            )
            self.assertEqual(
                conn.execute("SELECT next_request_at FROM hirify_api_state").fetchone()[0],
                NOW + timedelta(days=1, seconds=900),
            )

    def test_response_is_cached_and_reaches_existing_matcher_identity(self):
        from job_watcher.web_reader.hirify_processor import HirifyProcessor
        from job_watcher.telegram_reader.enrichment import apply_enrichment
        from job_watcher.matcher.live_processor import LiveMatcherProcessor
        from job_watcher.contracts.events import decode_event
        from tests.unit.test_hirify_normalization import vacancy

        with self.role_connection("telegram_reader") as conn:
            self.ingest(conn)
            request = self.request(conn)
            raw = decode_event(
                bytes(
                    conn.execute(
                        "SELECT body FROM outbox WHERE routing_key='publication.observed'"
                    ).fetchone()[0]
                ),
                "publication.observed",
            )

        class Client:
            last_meta = {}

            def request(self, method, path, **kwargs):
                return {"quota": {"read": {"remaining": 100}, "requests": {"remaining": 1000}}}

            def read_vacancy(self, ident):
                if ident != 123:
                    raise AssertionError("wrong vacancy")
                return vacancy()

        settings = make_live_settings(
            self, "web_reader", hirify_enabled=True, hirify_credentials_file="/unused/key"
        )
        processor = HirifyProcessor(settings, Client())
        with self.role_connection("web_reader") as conn:
            processor.handle(conn, request)
            response = decode_event(
                bytes(
                    conn.execute(
                        "SELECT body FROM outbox WHERE routing_key='publication.enriched'"
                    ).fetchone()[0]
                ),
                "publication.enriched",
            )
        with self.role_connection("telegram_reader") as conn:
            apply_enrichment(conn, response, NOW)
            enriched = decode_event(
                bytes(
                    conn.execute(
                        "SELECT body FROM outbox WHERE routing_key='publication.observed' ORDER BY created_at DESC LIMIT 1"
                    ).fetchone()[0]
                ),
                "publication.observed",
            )
        matcher = LiveMatcherProcessor(
            make_live_settings(self, "matcher").config.profiles, scored=True
        )
        with self.role_connection("matcher") as conn:
            matcher.handle(conn, raw)
            before = conn.execute("SELECT vacancy_id FROM vacancies").fetchone()[0]
            matcher.handle(conn, enriched)
            self.assertEqual(
                conn.execute("SELECT vacancy_id FROM vacancies").fetchall(), [(before,)]
            )
            facts = conn.execute(
                "SELECT facts FROM vacancy_versions ORDER BY vacancy_version DESC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(facts["company"], "Synthetic Systems")

    def test_nonurgent_description_read_preserves_notification_flag_in_api_content(self):
        from job_watcher.web_reader.hirify_processor import HirifyProcessor
        from tests.unit.test_hirify_normalization import vacancy
        from job_watcher.contracts.events import decode_event
        from psycopg.types.json import Jsonb

        settings = make_live_settings(
            self, "web_reader", hirify_enabled=True, hirify_credentials_file="/unused"
        )
        with self.role_connection("web_reader") as conn:
            conn.execute(
                "INSERT INTO hirify_cache VALUES(%s,%s,%s)",
                (123, datetime.now(UTC), Jsonb(vacancy())),
            )
            HirifyProcessor(settings, object()).detail(conn, 123, notify=False)
            route, body = conn.execute(
                "SELECT routing_key,body FROM outbox WHERE routing_key='vacancy.content.ready'"
            ).fetchone()
            self.assertFalse(decode_event(bytes(body), route).payload.notify)
