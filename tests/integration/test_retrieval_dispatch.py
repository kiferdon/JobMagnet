from datetime import UTC, datetime
from uuid import uuid4

from job_watcher.contracts.content import DescriptionRequest, PublicationReference
from job_watcher.contracts.events import EventEnvelope, decode_event
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings

NOW = datetime(2026, 11, 3, 8, tzinfo=UTC)


def request(target):
    return EventEnvelope(
        event_id=uuid4(),
        schema_version=1,
        occurred_at=NOW,
        correlation_id=uuid4(),
        payload=DescriptionRequest(
            request_id=uuid4(),
            publication=PublicationReference(
                source_id="allowed", external_id="1", source_revision=1, content_hash="a" * 64
            ),
            target_url=target,
        ),
    )


class RetrievalDispatchTests(ServiceCase):
    def test_general_job_uses_original_worker_independently_of_hirify_gate(self):
        from job_watcher.web_reader.dispatch import WebProcessor
        from job_watcher.web_reader.original_processor import OriginalProcessor
        from job_watcher.web_reader.safe_http import HTTPDocument

        calls = []

        def fetch(url, **kw):
            calls.append(url)
            kw["before_request"](url)
            return HTTPDocument(
                url,
                200,
                {"content-type": "text/html"},
                b'<html><script type="application/ld+json">{"@type":"JobPosting","title":"C++ developer","description":"Requirements C++. Build systems remotely."}</script></html>',
                "text/html",
                (),
            )

        settings = make_live_settings(
            self,
            "web_reader",
            content={"enabled": True},
            hirify_enabled=True,
            hirify_credentials_file="/unused",
        )
        handler = WebProcessor(
            settings,
            original=OriginalProcessor(settings.config.content, fetcher=fetch, clock=lambda: NOW),
            hirify=object(),
        )
        with self.role_connection("web_reader") as conn:
            conn.execute(
                "UPDATE hirify_api_state SET blocked_code='hirify_access_restricted' WHERE singleton"
            )
            handler.handle(conn, request("https://employer.example.test/job/42"))
            route, body = conn.execute(
                "SELECT routing_key,body FROM outbox WHERE routing_key='vacancy.description.resolved'"
            ).fetchone()
            self.assertEqual(decode_event(bytes(body), route).payload.outcome, "fetched")
            self.assertEqual(len(calls), 1)
            self.assertEqual(
                conn.execute("SELECT blocked_code FROM hirify_api_state").fetchone()[0],
                "hirify_access_restricted",
            )

    def test_hirify_job_keeps_using_its_official_description_adapter(self):
        from job_watcher.web_reader.dispatch import WebProcessor
        from tests.unit.test_hirify_normalization import vacancy

        calls = []

        class Hirify:
            def detail(self, conn, ident, refresh=False, notify=True):
                calls.append(ident)
                return vacancy()

        settings = make_live_settings(
            self,
            "web_reader",
            content={"enabled": True},
            hirify_enabled=True,
            hirify_credentials_file="/unused",
        )
        with self.role_connection("web_reader") as conn:
            WebProcessor(settings, hirify=Hirify()).handle(
                conn, request("https://hirify.me/jobs/123-systems-engineer")
            )
            route, body = conn.execute(
                "SELECT routing_key,body FROM outbox WHERE routing_key='vacancy.description.resolved'"
            ).fetchone()
            result = decode_event(bytes(body), route).payload
            self.assertEqual(calls, [123])
            self.assertEqual(result.content.adapter, "hirify_api")
            self.assertEqual(result.outcome, "fetched")
