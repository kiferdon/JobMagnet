from datetime import UTC, datetime
from hashlib import sha256
import hmac
import json
from uuid import uuid4

from tests.integration.support import ServiceCase

NOW = datetime(2026, 10, 27, 6, tzinfo=UTC)
SECRET = "synthetic-webhook-secret"


def delivery(event="vacancy.matched"):
    return {
        "event": event,
        "delivery_id": str(uuid4()),
        "delivered_at": NOW.isoformat(),
        "is_reopen": False,
        "feeds": [{"id": 7, "name": "Synthetic"}],
        "vacancy": {
            "title": "Systems engineer",
            "slug": "123-systems-engineer",
            "company_masked": False,
            "can_apply_directly": False,
            "skills": ["C++"],
            "specializations": [],
            "grades": [],
            "regions": [],
            "cities": [],
            "remote_type": None,
            "work_format": ["remote"],
            "salary": None,
            "vacancy_language": "en",
            "english_level": None,
        },
    }


def signed(body, *, timestamp=None):
    timestamp = timestamp or str(int(NOW.timestamp()))
    return {
        "X-Hirify-Event": json.loads(body)["event"],
        "X-Hirify-Delivery": json.loads(body)["delivery_id"],
        "X-Hirify-Timestamp": timestamp,
        "X-Hirify-Signature": "sha256="
        + hmac.new(SECRET.encode(), timestamp.encode() + b"." + body, sha256).hexdigest(),
    }


class HirifyWebhookTests(ServiceCase):
    def test_webhook_resolves_documented_feed_id_and_emits_full_web_publication(self):
        from job_watcher.web_reader.webhooks import accept_webhook
        from job_watcher.web_reader.hirify_processor import HirifyProcessor
        from job_watcher.contracts.events import decode_event
        from tests.live_helpers import make_live_settings
        from tests.unit.test_hirify_normalization import vacancy

        class Client:
            last_meta = {}

            def request(self, method, path, **kwargs):
                if path == "/me":
                    return {"quota": {"read": {"remaining": 100}, "requests": {"remaining": 1000}}}
                if path == "/feeds/7/vacancies":
                    return [{"vacancy_id": 123, "slug": "123-systems-engineer"}]
                raise AssertionError("undocumented lookup")

            def read_vacancy(self, ident):
                if ident != 123:
                    raise AssertionError("wrong ID")
                return vacancy()

        body = json.dumps(delivery()).encode()
        settings = make_live_settings(
            self, "web_reader", hirify_enabled=True, hirify_credentials_file="/unused/key"
        )
        with self.role_connection("web_reader") as conn:
            accept_webhook(conn, signed(body), body, SECRET, NOW)
            item = conn.execute("SELECT body FROM jobs").fetchone()[0]
            HirifyProcessor(settings, Client()).handle(
                conn, decode_event(bytes(item), "hirify.webhook")
            )
            payload = conn.execute("SELECT payload FROM publications").fetchone()[0]
            self.assertEqual(payload["source_type"], "web")
            self.assertEqual(payload["external_id"], "123")
            self.assertIn("Build C++ services and tools.", payload["text"])
            self.assertEqual(
                conn.execute("SELECT routing_key FROM outbox ORDER BY routing_key").fetchall(),
                [("publication.observed",), ("vacancy.content.ready",)],
            )

    def test_signed_delivery_is_durable_duplicate_free_and_async(self):
        from job_watcher.web_reader.webhooks import accept_webhook

        body = json.dumps(delivery()).encode()
        with self.role_connection("web_reader") as conn:
            self.assertTrue(accept_webhook(conn, signed(body), body, SECRET, NOW))
            self.assertFalse(accept_webhook(conn, signed(body), body, SECRET, NOW))
            self.assertEqual(conn.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 0)

    def test_bad_signature_expired_or_mismatched_delivery_creates_no_work(self):
        from job_watcher.web_reader.webhooks import accept_webhook

        body = json.dumps(delivery()).encode()
        headers = signed(body)
        for changes in [
            {"X-Hirify-Signature": "sha256=wrong"},
            {"X-Hirify-Delivery": str(uuid4())},
        ]:
            with self.role_connection("web_reader") as conn:
                with self.assertRaises(ValueError):
                    accept_webhook(conn, dict(headers, **changes), body, SECRET, NOW)
                self.assertEqual(conn.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
        with self.role_connection("web_reader") as conn, self.assertRaises(ValueError):
            accept_webhook(conn, signed(body, timestamp="1"), body, SECRET, NOW)

    def test_test_event_is_accepted_without_becoming_a_vacancy(self):
        from job_watcher.web_reader.webhooks import accept_webhook

        body = json.dumps(
            {
                "event": "webhook.test",
                "delivery_id": str(uuid4()),
                "delivered_at": NOW.isoformat(),
                "endpoint": {"id": 1, "name": "Synthetic"},
            }
        ).encode()
        with self.role_connection("web_reader") as conn:
            self.assertTrue(accept_webhook(conn, signed(body), body, SECRET, NOW))
            self.assertEqual(conn.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM hirify_webhook_deliveries").fetchone()[0], 1
            )

    def test_web_publication_reuses_identity_assigned_before_link_extraction(self):
        from job_watcher.matcher.repository import observe
        from job_watcher.contracts.live import PublicationV2
        from tests.live_helpers import live_publication_data
        from job_watcher.domain.identity import canonical_key

        raw = PublicationV2.model_validate_json(
            json.dumps(live_publication_data(application_url=None, candidate_urls=[]))
        )
        enriched = PublicationV2.model_validate_json(
            json.dumps(
                live_publication_data(
                    source_revision=2, application_url="https://hirify.me/jobs/123-systems-engineer"
                )
            )
        )
        web = PublicationV2.model_validate_json(
            json.dumps(
                live_publication_data(
                    source_id="hirify-api",
                    source_type="web",
                    external_id="123",
                    application_url="https://hirify.me/jobs/123-systems-engineer",
                )
            )
        )
        with self.role_connection("matcher") as conn:
            initial = observe(conn, raw)[0]
            self.assertNotEqual(canonical_key(raw), canonical_key(enriched))
            observe(conn, enriched)
            self.assertEqual(observe(conn, web)[0], initial)
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 1)
