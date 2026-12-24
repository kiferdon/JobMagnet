"""Source destinations cross owning schemas through scoped request/result events."""

from datetime import timedelta
import json
from uuid import uuid4
from unittest.mock import Mock
from tests.integration.support import ServiceCase
from tests.integration import test_preparation as helpers
from tests.integration.test_digests import NOW
from job_watcher.contracts.application_links import ApplicationLinkResolved


class ApplicationLinkDatabaseTests(ServiceCase):
    prepare = helpers.PreparationTests.prepare
    accept = helpers.PreparationTests.accept
    setup_selection = helpers.PreparationTests.setup_selection

    def test_request_is_durable_idempotent_and_resolved_link_wins_without_changing_context(self):
        from job_watcher.telegram_bot.application_links import request_link, accept_link_result
        from job_watcher.telegram_bot.preparation_repository import preferred_url

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            evaluation, part, _ = self.setup_selection(conn, config)
            payload = evaluation.model_copy(
                update={"application_url": "https://hirify.me/jobs/12-test"}
            ).model_dump(mode="json")
            request = request_link(conn, config, payload, part, NOW)
            self.assertEqual(request_link(conn, config, payload, part, NOW), request)
            old = conn.execute("SELECT payload FROM application_contexts").fetchone()[0]
            result = ApplicationLinkResolved(
                **request.model_dump(),
                status="resolved",
                destination_url="https://careers.example.org/vacancy/12",
            )
            self.assertTrue(accept_link_result(conn, result, config, NOW))
            self.assertEqual(preferred_url(conn, payload), result.destination_url)
            self.assertEqual(
                conn.execute("SELECT payload FROM application_contexts").fetchone()[0], old
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.application-link.requested'"
                ).fetchone()[0],
                1,
            )
            forged = result.model_copy(update={"request_id": uuid4()})
            self.assertFalse(accept_link_result(conn, forged, config, NOW))

    def test_worker_caches_reveal_and_never_repeats_unknown_post_after_crash(self):
        from job_watcher.web_reader.application_links import resolve_request
        from job_watcher.contracts.application_links import ApplicationLinkRequest

        settings = self.prepare()
        config = settings.config
        request = ApplicationLinkRequest(
            request_id=uuid4(),
            owner_id=config.owner_id,
            vacancy_id=uuid4(),
            vacancy_version=1,
            canonical_url="https://hirify.me/jobs/12-test",
            requested_at=NOW,
        )
        client = Mock()
        client.request.return_value = {
            "abilities": ["agent:reveal"],
            "quota": {"reveal": {"remaining": 2}},
        }
        client.reveal_vacancy.return_value = {"source_url": "https://jobs.example.org/12"}
        with self.role_connection("web_reader") as conn:
            first = resolve_request(conn, request, config, client, NOW)
            self.assertEqual(first.status, "resolved")
            again = resolve_request(
                conn,
                request.model_copy(update={"request_id": uuid4()}),
                config,
                client,
                NOW + timedelta(seconds=1),
            )
            self.assertEqual(again.destination_url, first.destination_url)
            self.assertEqual(client.reveal_vacancy.call_count, 1)
            other = request.model_copy(
                update={"canonical_url": "https://hirify.me/jobs/13-test", "request_id": uuid4()}
            )
            uncertain = resolve_request(conn, other, config, client, NOW, attempt=2)
            self.assertEqual(uncertain.status, "uncertain")
            self.assertEqual(client.reveal_vacancy.call_count, 1)

    def test_no_reveal_when_owner_or_existing_quota_does_not_allow_it(self):
        from job_watcher.web_reader.application_links import resolve_request
        from job_watcher.contracts.application_links import ApplicationLinkRequest

        config = self.prepare().config
        request = ApplicationLinkRequest(
            request_id=uuid4(),
            owner_id=config.owner_id,
            vacancy_id=uuid4(),
            vacancy_version=1,
            canonical_url="https://hirify.me/jobs/12-test",
            requested_at=NOW,
        )
        client = Mock()
        client.request.return_value = {
            "abilities": ["agent:reveal"],
            "quota": {"reveal": {"remaining": 0}},
        }
        with self.role_connection("web_reader") as conn:
            self.assertEqual(resolve_request(conn, request, config, client, NOW).status, "quota")
            client.reveal_vacancy.assert_not_called()
            with self.assertRaises(ValueError):
                resolve_request(
                    conn, request.model_copy(update={"owner_id": "another"}), config, client, NOW
                )

    def test_already_known_original_does_not_consume_reveal_quota(self):
        from job_watcher.telegram_bot.application_links import request_link

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value, part, _ = self.setup_selection(conn, config)
            conn.execute(
                "UPDATE application_contexts SET payload=jsonb_set(payload,'{original_url}',to_jsonb('https://jobs.example.org/known'::text))"
            )
            payload = value.model_copy(
                update={"application_url": "https://hirify.me/jobs/12-test"}
            ).model_dump(mode="json")
            self.assertIsNone(request_link(conn, config, payload, part, NOW))
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.application-link.requested'"
                ).fetchone()[0],
                0,
            )

    def test_strong_card_requests_source_and_result_edits_that_card_via_valid_inbox(self):
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor
        from job_watcher.contracts.events import EventEnvelope, encode_event, decode_event
        from job_watcher.contracts.application_links import ApplicationLinkRequest
        from job_watcher.infrastructure.inbox import persist_input
        from tests.integration.test_digests import scored

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value = scored("0.95").model_copy(
                update={"application_url": "https://hirify.me/jobs/12-test"}
            )
            self.accept(conn, config, value)
            request = ApplicationLinkRequest.model_validate_json(
                json.dumps(
                    conn.execute("SELECT payload FROM application_link_requests").fetchone()[0]
                )
            )
            part = conn.execute(
                "SELECT part_id,reply_markup FROM outbound_parts WHERE purpose='alert'"
            ).fetchone()
            self.assertTrue(
                any(
                    b.get("callback_data")
                    for row in part[1]["inline_keyboard"]
                    for b in row
                    if b["text"] == "Open vacancy"
                )
            )
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=71 WHERE part_id=%s",
                (part[0],),
            )
            result = ApplicationLinkResolved(
                **request.model_dump(),
                status="resolved",
                destination_url="https://careers.example.org/12",
            )
            envelope = EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=NOW,
                correlation_id=request.request_id,
                payload=result,
            )
            wire = encode_event(envelope)
            persist_input(conn, "telegram_bot", "vacancy.application-link.resolved", wire)
            self.assertEqual(conn.execute("SELECT count(*) FROM quarantine").fetchone()[0], 0)
            LiveNotificationProcessor(config).handle(
                conn, decode_event(wire, "vacancy.application-link.resolved")
            )
            edit = conn.execute(
                "SELECT reply_markup,parse_mode,target_part_id FROM outbound_parts WHERE operation='edit'"
            ).fetchone()
            self.assertEqual((edit[1], edit[2]), ("HTML", part[0]))
            self.assertEqual(edit[0]["inline_keyboard"][-1][0]["url"], result.destination_url)

    def test_telegram_post_card_opens_the_post_without_a_source_request(self):
        from tests.integration.test_digests import scored

        config = self.prepare().config
        post = "https://t.me/synthetic_jobs/42"
        with self.role_connection("telegram_bot") as conn:
            # A Telegram post carries no application link, only the post's own URL.
            value = scored("0.95").model_copy(
                update={"application_url": None, "publication_urls": [post]}
            )
            self.accept(conn, config, value)
            markup = conn.execute(
                "SELECT reply_markup FROM outbound_parts WHERE purpose='alert'"
            ).fetchone()[0]
            self.assertIn(
                {"text": "Open vacancy", "url": post},
                [b for row in markup["inline_keyboard"] for b in row],
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM application_link_requests").fetchone()[0], 0
            )

    def test_open_source_while_automatic_resolution_is_pending_still_opens_a_dialog(self):
        from job_watcher.telegram_bot.application_links import request_link
        from job_watcher.telegram_bot.preparation_repository import prepare_vacancy, session_row

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value, part, _ = self.setup_selection(conn, config)
            payload = value.model_copy(
                update={"application_url": "https://hirify.me/jobs/12-test"}
            ).model_dump(mode="json")
            pending = request_link(conn, config, payload, part, NOW)
            ident = prepare_vacancy(
                conn, config, value.vacancy_id, 1, part, NOW, evaluation=payload, show_anchor=False
            )
            self.assertEqual(
                request_link(
                    conn, config, payload, part, NOW, session=session_row(conn, ident, config)
                ),
                pending,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE preparation_role='source'"
                ).fetchone()[0],
                1,
            )

    def test_source_result_during_send_queues_edit_after_confirmation(self):
        from job_watcher.telegram_bot.application_links import accept_link_result
        from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
        from job_watcher.contracts.application_links import ApplicationLinkRequest
        from tests.integration.test_digests import scored

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            self.accept(
                conn,
                config,
                scored("0.95").model_copy(
                    update={"application_url": "https://hirify.me/jobs/12-test"}
                ),
            )
            sending = claim_part(conn, NOW, config)
            request = ApplicationLinkRequest.model_validate_json(
                json.dumps(
                    conn.execute("SELECT payload FROM application_link_requests").fetchone()[0]
                )
            )
            result = ApplicationLinkResolved(
                **request.model_dump(),
                status="resolved",
                destination_url="https://careers.example.org/job/12",
            )
            accept_link_result(conn, result, config, NOW)
            self.assertIsNone(claim_part(conn, NOW, config))
            complete_part(conn, sending, 71, NOW)
            edit = claim_part(conn, NOW, config)
            self.assertIsNotNone(edit)
            self.assertEqual((edit.operation, edit.target_message_id), ("edit", 71))
            self.assertEqual(
                edit.reply_markup["inline_keyboard"][-1][0]["url"], result.destination_url
            )
