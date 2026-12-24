"""Custom owner URLs use durable retrieval and unassessed preparation."""

from uuid import uuid4
from job_watcher.contracts.assistant import AssistantPlan
from job_watcher.contracts.content import CustomDescriptionResult, VacancyContent
from job_watcher.contracts.events import EventEnvelope
from job_watcher.telegram_bot.assistant_repository import (
    claim_assistant_task,
    save_assistant_plan,
    complete_assistant_task,
    save_assistant_action,
)
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.application_events import store_application_event
from tests.integration import test_assistant_job_cards as card_helpers
from tests.integration.test_assistant_job_cards import NOW
from tests.integration import test_assistant_intake as helpers
from tests.live_helpers import make_live_settings
from tests.integration.support import ServiceCase


class CustomPreparationTests(ServiceCase):
    apply = card_helpers.AssistantJobCardTests.apply

    def setup_task(self, conn):
        settings = make_live_settings(self, "telegram_bot", assistant={"enabled": True})
        persist_bot_update(conn, helpers.AssistantIntakeTests.update(self), settings.config, NOW)
        persist_bot_update(
            conn,
            helpers.AssistantIntakeTests.update(
                self, 2, "/do preparecv(https://example.com/jobs/1)"
            ),
            settings.config,
            NOW,
        )
        claim = claim_assistant_task(conn, settings.config, NOW)
        plan = AssistantPlan(
            actions=[dict(kind="prepare_custom_job", key="cv", url="https://example.com/jobs/1")]
        )
        save_assistant_plan(conn, claim, plan.model_dump(mode="json"), {}, NOW)
        outcome = self.apply(conn, settings, claim, plan.actions[0])
        self.assertEqual(outcome["state"], "pending")
        ident = conn.execute("SELECT request_id FROM custom_job_requests").fetchone()[0]
        return settings, claim, outcome, ident

    def result(self, settings, ident, **extra):
        return EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=NOW,
            correlation_id=uuid4(),
            payload=CustomDescriptionResult(
                request_id=ident,
                owner_id=settings.config.owner_id,
                target_url="https://example.com/jobs/1",
                outcome="fetched",
                content=VacancyContent(
                    origin="original_page",
                    key="https://example.com/jobs/1",
                    text="C++ Engineer\nFull job description",
                    fetched_at=NOW,
                ),
                **extra,
            ),
        )

    def test_result_is_idempotent_and_final_checkpoint_cannot_replace_receipt(self):
        with self.role_connection("telegram_bot") as conn:
            settings, claim, pending, ident = self.setup_task(conn)
            event = self.result(settings, ident)
            self.assertTrue(store_application_event(conn, event, settings.config))
            self.assertTrue(store_application_event(conn, event, settings.config))
            self.assertEqual(
                conn.execute("SELECT count(*) FROM preparation_sessions").fetchone()[0], 1
            )
            snapshot = conn.execute("SELECT evaluation FROM preparation_sessions").fetchone()[0]
            self.assertTrue(snapshot["unassessed"])
            self.assertEqual(conn.execute("SELECT count(*) FROM evaluations").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 0)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.application-context.ready'"
                ).fetchone()[0],
                1,
            )
            context = conn.execute("SELECT payload FROM application_contexts").fetchone()[0]
            self.assertEqual(context["content"]["sha256"], event.payload.content.content_sha256)
            save_assistant_action(conn, claim, "cv", pending, NOW)
            complete_assistant_task(conn, claim, {"actions": {"cv": pending}}, {}, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
                ).fetchone()[0],
                "applied",
            )

    def test_cancelled_and_wrong_owner_results_are_ignored(self):
        with self.role_connection("telegram_bot") as conn:
            settings, claim, pending, ident = self.setup_task(conn)
            event = self.result(settings, ident)
            wrong = event.model_copy(
                update={"payload": event.payload.model_copy(update={"owner_id": "other"})}
            )
            store_application_event(conn, wrong, settings.config)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM application_contexts").fetchone()[0], 0
            )
            conn.execute(
                "UPDATE assistant_tasks SET cancel_requested=true WHERE task_id=%s",
                (claim.task_id,),
            )
            store_application_event(conn, event, settings.config)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM preparation_sessions").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT state FROM custom_job_requests").fetchone()[0], "cancelled"
            )

    def test_preparation_generates_exact_v4_only_after_explicit_callback(self):
        from psycopg.types.json import Jsonb
        from job_watcher.contracts.events import decode_event

        with self.role_connection("telegram_bot") as conn:
            settings, claim, pending, ident = self.setup_task(conn)
            conn.execute(
                "INSERT INTO resume_catalog VALUES(%s,%s,%s)",
                (
                    settings.config.owner_id,
                    Jsonb(
                        [
                            dict(
                                template_id="cpp-en",
                                version=1,
                                market="international",
                                language="en",
                            )
                        ]
                    ),
                    NOW,
                ),
            )
            event = self.result(settings, ident)
            store_application_event(conn, event, settings.config)
            self.assertEqual(conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0], 0)
            markup = conn.execute(
                "SELECT reply_markup FROM outbound_parts WHERE assistant_role='custom:cv:0'"
            ).fetchone()[0]
            callback = helpers.AssistantIntakeTests.update(self, 3, None).model_copy(
                update={
                    "callback_id": "prepare",
                    "callback_data": markup["inline_keyboard"][0][0]["callback_data"],
                }
            )
            persist_bot_update(conn, callback, settings.config, NOW)
            panel = conn.execute(
                "SELECT reply_markup FROM outbound_parts WHERE purpose='preparation' ORDER BY created_at DESC LIMIT 1"
            ).fetchone()[0]
            buttons = {b["text"]: b for row in panel["inline_keyboard"] for b in row}
            self.assertNotIn("Match feedback", buttons)
            generate = callback.model_copy(
                update={
                    "update_id": 4,
                    "callback_id": "generate",
                    "callback_data": buttons["Generate PDF"]["callback_data"],
                }
            )
            persist_bot_update(conn, generate, settings.config, NOW)
            raw = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='application.draft.requested'"
            ).fetchone()[0]
            request = decode_event(bytes(raw), "application.draft.requested")
            self.assertEqual(request.schema_version, 4)
            self.assertEqual(
                request.payload.context.content.sha256, event.payload.content.content_sha256
            )
            self.assertIsNone(request.payload.context.content.source)

    def test_custom_retrieval_and_cross_kind_cache_never_reuse_source_provenance(self):
        from job_watcher.config_content import ContentSettings
        from job_watcher.contracts.content import CustomDescriptionRequest
        from job_watcher.web_reader.original_processor import (
            CustomOriginalProcessor,
            OriginalProcessor,
        )
        from tests.integration.test_original_processor import Fetcher, request
        from job_watcher.contracts.events import decode_event

        custom = EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=NOW,
            correlation_id=uuid4(),
            payload=CustomDescriptionRequest(
                request_id=uuid4(),
                owner_id="owner",
                target_url="https://careers.example.org/jobs/42",
            ),
        )
        settings = ContentSettings(enabled=True, host_interval_seconds=0)
        fetcher = Fetcher()
        with self.role_connection("web_reader") as conn:
            processor = CustomOriginalProcessor(settings, fetcher=fetcher, clock=lambda: NOW)
            processor.handle(conn, custom)
            OriginalProcessor(settings, fetcher=fetcher, clock=lambda: NOW).handle(conn, request())
            another = custom.model_copy(
                update={"payload": custom.payload.model_copy(update={"request_id": uuid4()})}
            )
            processor.handle(conn, another)
            rows = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='custom.description.resolved'"
            ).fetchall()
            self.assertEqual(len(rows), 2)
            for (raw,) in rows:
                result = decode_event(bytes(raw), "custom.description.resolved").payload
                self.assertIsNone(result.content.source)
            self.assertEqual(len(fetcher.calls), 1)

    def test_regular_cache_can_be_rebound_to_custom_owner(self):
        from job_watcher.config_content import ContentSettings
        from job_watcher.contracts.content import CustomDescriptionRequest
        from job_watcher.web_reader.original_processor import (
            CustomOriginalProcessor,
            OriginalProcessor,
        )
        from tests.integration.test_original_processor import Fetcher, request

        config = ContentSettings(enabled=True, host_interval_seconds=0)
        fetcher = Fetcher()
        with self.role_connection("web_reader") as conn:
            event = request()
            OriginalProcessor(config, fetcher=fetcher, clock=lambda: NOW).handle(conn, event)
            custom = event.model_copy(
                update={
                    "event_id": uuid4(),
                    "payload": CustomDescriptionRequest(
                        request_id=uuid4(), owner_id="owner", target_url=event.payload.target_url
                    ),
                }
            )
            CustomOriginalProcessor(config, fetcher=fetcher, clock=lambda: NOW).handle(conn, custom)
            self.assertEqual(len(fetcher.calls), 1)

    def test_generic_content_cache_rebinds_both_normal_and_custom_routes(self):
        from job_watcher.config_content import ContentSettings
        from job_watcher.contracts.content import CustomDescriptionRequest, PublicationReference
        from job_watcher.contracts.events import decode_event
        from job_watcher.web_reader.original_processor import (
            CustomOriginalProcessor,
            OriginalProcessor,
        )
        from tests.integration.test_original_processor import Fetcher, request
        from tests.unit.test_readable_job_pages import DESCRIPTION

        config = ContentSettings(enabled=True, host_interval_seconds=0)
        with self.role_connection("web_reader") as conn:
            for custom_first in (False, True):
                url = f"https://example.org/opportunity/{int(custom_first)}"
                source = PublicationReference(
                    source_id="new-source",
                    external_id=str(int(custom_first)),
                    source_revision=3,
                    content_hash="c" * 64,
                )
                parent = PublicationReference(
                    source_id="parent", external_id="101", source_revision=1, content_hash="d" * 64
                )
                normal = request(url, publication=source, parent=parent, notify=True)
                custom = normal.model_copy(
                    update={
                        "event_id": uuid4(),
                        "payload": CustomDescriptionRequest(
                            request_id=uuid4(), owner_id="owner", target_url=url
                        ),
                    }
                )
                fetcher = Fetcher(body=("<main>" + DESCRIPTION + "</main>").encode())
                ordinary = OriginalProcessor(config, fetcher=fetcher, clock=lambda: NOW)
                personal = CustomOriginalProcessor(config, fetcher=fetcher, clock=lambda: NOW)
                if custom_first:
                    personal.handle(conn, custom)
                    ordinary.handle(conn, normal)
                else:
                    ordinary.handle(conn, normal)
                    personal.handle(conn, custom)
                rows = conn.execute(
                    "SELECT routing_key,body FROM outbox WHERE routing_key IN ('vacancy.description.resolved','custom.description.resolved')"
                ).fetchall()
                results = [decode_event(bytes(raw), route).payload for route, raw in rows]
                results = [result for result in results if result.target_url == url]
                regular = next(
                    result for result in results if not isinstance(result, CustomDescriptionResult)
                )
                personal_result = next(
                    result for result in results if isinstance(result, CustomDescriptionResult)
                )
                self.assertEqual(personal_result.owner_id, "owner")
                self.assertIsNone(personal_result.content.source)
                self.assertIsNone(personal_result.content.parent)
                self.assertFalse(personal_result.content.notify)
                self.assertEqual(regular.content.source, source)
                self.assertEqual(regular.content.parent, parent)
                self.assertTrue(regular.content.notify)
                self.assertEqual(regular.content.adapter, "generic_html")
                self.assertEqual(
                    regular.content.content_sha256, personal_result.content.content_sha256
                )
                self.assertEqual(len(fetcher.calls), 1)

    def test_writer_consumes_exact_content_on_independent_result_route(self):
        from job_watcher.application_writer.processor import WriterProcessor
        from job_watcher.infrastructure.inbox import INPUT_ROUTES

        settings = make_live_settings(self, "application_writer")
        event = self.result(settings, uuid4())
        with self.role_connection("application_writer") as conn:
            writer = WriterProcessor(settings)
            writer.handle(conn, event)
            writer.handle(conn, event)
            self.assertEqual(
                conn.execute("SELECT text_body FROM source_contents").fetchone()[0],
                event.payload.content.text,
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM source_contents").fetchone()[0], 1)
        self.assertIn("custom.description.resolved", INPUT_ROUTES["application_writer"])
        self.assertIn("custom.description.resolved", INPUT_ROUTES["telegram_bot"])
        self.assertNotIn("custom.description.resolved", INPUT_ROUTES["matcher"])

    def test_retry_remains_pending_but_failure_settles_without_context(self):
        from datetime import timedelta

        with self.role_connection("telegram_bot") as conn:
            settings, claim, pending, ident = self.setup_task(conn)
            result = CustomDescriptionResult(
                request_id=ident,
                owner_id=settings.config.owner_id,
                target_url="https://example.com/jobs/1",
                outcome="failed",
                error_code="timeout",
                retry_after=NOW + timedelta(seconds=30),
            )
            event = EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=result,
            )
            store_application_event(conn, event, settings.config)
            self.assertEqual(
                conn.execute("SELECT state FROM custom_job_requests").fetchone()[0], "pending"
            )
            final = event.model_copy(
                update={
                    "event_id": uuid4(),
                    "payload": result.model_copy(update={"retry_after": None}),
                }
            )
            store_application_event(conn, final, settings.config)
            self.assertEqual(
                conn.execute("SELECT state FROM custom_job_requests").fetchone()[0], "failed"
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM application_contexts").fetchone()[0], 0
            )
            save_assistant_action(conn, claim, "cv", pending, NOW)
            self.assertEqual(
                conn.execute("SELECT state FROM assistant_actions").fetchone()[0], "failed"
            )

    def test_pending_checkpoint_preserves_clarification_and_cancellation_receipts(self):
        from psycopg.types.json import Jsonb

        with self.role_connection("telegram_bot") as conn:
            settings, claim, pending, ident = self.setup_task(conn)
            for state in ("needs_clarification", "cancelled"):
                settled = {"state": state, "text": "Settled by asynchronous handling."}
                conn.execute(
                    "UPDATE assistant_actions SET state=%s,outcome=%s", (state, Jsonb(settled))
                )
                save_assistant_action(conn, claim, "cv", pending, NOW)
                self.assertEqual(
                    conn.execute("SELECT outcome FROM assistant_actions").fetchone()[0], settled
                )

    def _saved_custom_target(self, conn, *, invalidated):
        from psycopg.types.json import Jsonb
        from job_watcher.contracts.applications import ApplicationContextV2, ContentReferenceV2

        settings, value, claim, card = card_helpers.AssistantJobCardTests.setup_task(self, conn)
        action = AssistantPlan(
            actions=[dict(kind="prepare_custom_job", key=card.key, url=value.application_url)]
        ).actions[0]
        conn.execute(
            "UPDATE assistant_tasks SET plan=%s WHERE task_id=%s",
            (Jsonb(AssistantPlan(actions=[action]).model_dump(mode="json")), claim.task_id),
        )
        conn.execute(
            "UPDATE assistant_actions SET kind='prepare_custom_job' WHERE task_id=%s",
            (claim.task_id,),
        )
        context = ApplicationContextV2(
            vacancy_id=value.vacancy_id,
            vacancy_version=value.vacancy_version,
            content=ContentReferenceV2(
                origin="original_page", canonical_url=value.application_url, sha256="a" * 64
            ),
            fetched_at=NOW,
        )
        conn.execute(
            "INSERT INTO application_contexts VALUES(%s,%s,%s)",
            (value.vacancy_id, value.vacancy_version, Jsonb(context.model_dump(mode="json"))),
        )
        if invalidated:
            conn.execute(
                "INSERT INTO processing_decisions(vacancy_id,sequence,through_version,state,payload,invalidated_through) VALUES(%s,1,%s,'pending','{}'::jsonb,%s)",
                (value.vacancy_id, value.vacancy_version, value.vacancy_version),
            )
        return settings, claim, action

    def test_current_complete_saved_context_reuses_card(self):
        with self.role_connection("telegram_bot") as conn:
            settings, claim, action = self._saved_custom_target(conn, invalidated=False)
            self.assertEqual(self.apply(conn, settings, claim, action)["state"], "applied")
            self.assertEqual(
                conn.execute("SELECT count(*) FROM custom_job_requests").fetchone()[0], 0
            )

    def test_invalidated_complete_saved_context_falls_through_to_retrieval(self):
        with self.role_connection("telegram_bot") as conn:
            settings, claim, action = self._saved_custom_target(conn, invalidated=True)
            self.assertEqual(self.apply(conn, settings, claim, action)["state"], "pending")
            self.assertEqual(
                conn.execute("SELECT count(*) FROM custom_job_requests").fetchone()[0], 1
            )

    def _clarification_result_order(self, conn, *, checkpoint_first):
        from psycopg.types.json import Jsonb

        question = "Which additional profile should I use?"
        settings, claim, pending, ident = self.setup_task(conn)
        conn.execute(
            "UPDATE assistant_tasks SET plan=jsonb_set(plan,'{question}',%s) WHERE task_id=%s",
            (Jsonb(question), claim.task_id),
        )
        summary = {"actions": {"cv": pending}, "question": question}
        if checkpoint_first:
            complete_assistant_task(conn, claim, summary, {}, NOW)
        store_application_event(conn, self.result(settings, ident), settings.config)
        # Even before final assistant completion, durable result must retain the saved plan question.
        result = conn.execute(
            "SELECT result FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
        ).fetchone()[0]
        self.assertEqual(result["question"], question)
        self.assertEqual(result["state"], "needs_clarification")
        if not checkpoint_first:
            complete_assistant_task(conn, claim, summary, {}, NOW)
        row = conn.execute(
            "SELECT state,question,result FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
        ).fetchone()
        self.assertEqual(row[:2], ("needs_clarification", question))
        self.assertEqual(row[2]["question"], question)
        self.assertEqual(row[2]["actions"]["cv"]["state"], "applied")

    def test_async_result_after_checkpoint_keeps_outstanding_clarification(self):
        with self.role_connection("telegram_bot") as conn:
            self._clarification_result_order(conn, checkpoint_first=True)

    def test_async_result_before_checkpoint_keeps_saved_plan_clarification(self):
        with self.role_connection("telegram_bot") as conn:
            self._clarification_result_order(conn, checkpoint_first=False)

    def test_child_resolution_before_two_delayed_results_does_not_revive_question(self):
        from datetime import timedelta
        from psycopg.types.json import Jsonb

        question = "Apply the additional preference globally?"
        with self.role_connection("telegram_bot") as conn:
            settings, parent, pending, first = self.setup_task(conn)
            second = uuid4()
            conn.execute(
                "INSERT INTO assistant_actions(task_id,action_key,kind,state,outcome) VALUES(%s,'second','prepare_custom_job','pending',%s)",
                (parent.task_id, Jsonb(pending)),
            )
            conn.execute(
                "INSERT INTO custom_job_requests(request_id,owner_id,task_id,action_key,target_url,created_at) VALUES(%s,%s,%s,'second','https://example.com/jobs/1',%s)",
                (second, settings.config.owner_id, parent.task_id, NOW),
            )
            conn.execute(
                "UPDATE assistant_tasks SET plan=jsonb_set(plan,'{question}',%s) WHERE task_id=%s",
                (Jsonb(question), parent.task_id),
            )
            complete_assistant_task(
                conn,
                parent,
                {"actions": {"cv": pending, "second": pending}, "question": question},
                {},
                NOW,
                settings.config,
            )
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=200 WHERE assistant_task_id=%s AND assistant_role LIKE 'result:%%'",
                (parent.task_id,),
            )
            later = NOW + timedelta(minutes=5)
            persist_bot_update(
                conn, helpers.AssistantIntakeTests.update(self, 3, "yes"), settings.config, later
            )
            child = claim_assistant_task(conn, settings.config, later)
            self.assertEqual(child.parent_task_id, parent.task_id)
            complete_assistant_task(
                conn, child, {"state": "applied", "text": "Confirmed."}, {}, later, settings.config
            )
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM assistant_tasks WHERE task_id=%s", (parent.task_id,)
                ).fetchone()[0],
                "resolved",
            )
            for ident in (first, second):
                store_application_event(conn, self.result(settings, ident), settings.config)
                row = conn.execute(
                    "SELECT state,question,result FROM assistant_tasks WHERE task_id=%s",
                    (parent.task_id,),
                ).fetchone()
                self.assertNotEqual(row[0], "needs_clarification")
                self.assertIsNone(row[1])
                self.assertIsNone(row[2]["question"])

    def test_v1_discovered_listing_never_prepares_cv_and_late_success_is_ignored(self):
        with self.role_connection("telegram_bot") as conn:
            settings, claim, pending, ident = self.setup_task(conn)
            listing = CustomDescriptionResult(
                request_id=ident,
                owner_id=settings.config.owner_id,
                target_url="https://example.com/jobs/1",
                outcome="listing",
                links=["https://careers.example.test/jobs/42"],
            )
            event = EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=listing,
            )
            store_application_event(conn, event, settings.config)
            store_application_event(conn, event, settings.config)
            store_application_event(conn, self.result(settings, ident), settings.config)
            self.assertEqual(
                conn.execute("SELECT state FROM custom_job_requests").fetchone()[0], "failed"
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM preparation_sessions").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM application_contexts").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key IN ('application.draft.requested','vacancy.application-context.ready')"
                ).fetchone()[0],
                0,
            )
