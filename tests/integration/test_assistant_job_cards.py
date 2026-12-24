"""Real manual job cards are durable, owner-bound and lead to CV preparation."""

from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.assistant.actions import action_id
from job_watcher.assistant.project_query import service_query
from job_watcher.contracts.assistant import AssistantPlan
from job_watcher.telegram_bot.assistant_repository import (
    claim_assistant_task,
    save_assistant_plan,
)
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
from job_watcher.telegram_bot.processor import LiveNotificationProcessor
from tests.integration.support import ServiceCase
from tests.integration import test_assistant_intake as intake_helpers
from tests.live_helpers import make_live_evaluation, make_live_settings, live_evaluation_event


NOW = datetime(2026, 11, 2, 19, tzinfo=UTC)  # Midnight in Yekaterinburg.


class AssistantJobCardTests(ServiceCase):
    def setup_task(self, conn, **target):
        settings = make_live_settings(self, "telegram_bot", assistant={"enabled": True})
        config = settings.config
        persist_bot_update(conn, intake_helpers.AssistantIntakeTests.update(self), config, NOW)
        value = make_live_evaluation(notify=False)
        value = value.model_copy(
            update={"facts": value.facts.model_copy(update={"company": "Example & Co"})}
        )
        LiveNotificationProcessor(config).handle(conn, live_evaluation_event(value))
        persist_bot_update(
            conn,
            intake_helpers.AssistantIntakeTests.update(
                self, 2, "/do Send a job card for Example & Co"
            ),
            config,
            NOW,
        )
        claim = claim_assistant_task(conn, config, NOW)
        plan = AssistantPlan.model_validate_json(
            json.dumps(
                {
                    "actions": [
                        {
                            "kind": "send_job_card",
                            "key": "card",
                            **(target or {"query": "Example & Co"}),
                        }
                    ]
                }
            )
        )
        save_assistant_plan(conn, claim, plan.model_dump(mode="json"), {}, NOW)
        return settings, value, claim, plan.actions[0]

    def apply(self, conn, settings, claim, action):
        return service_query(
            conn,
            settings,
            {
                "operation": "apply_action",
                "arguments": {
                    "claim": claim.model_dump(mode="json"),
                    "action": action.model_dump(mode="json"),
                    "action_id": str(action_id(claim, action.key)),
                },
            },
            NOW,
        )

    def test_silent_job_card_has_working_prepare_and_generate_controls_during_quiet_hours(self):
        from job_watcher.contracts.applications import ApplicationContext, source_content_reference

        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, action = self.setup_task(conn)
            outcome = self.apply(conn, settings, claim, action)
            self.assertEqual(outcome.get("state"), "applied", outcome)
            card = conn.execute(
                "SELECT body,parse_mode,reply_markup,part_id FROM outbound_parts WHERE assistant_role='card:card:0'"
            ).fetchone()
            self.assertIn("Example &amp; Co", card[0])
            self.assertEqual(card[1], "HTML")
            buttons = {b["text"]: b for row in card[2]["inline_keyboard"] for b in row}
            self.assertIn("Prepare CV", buttons)
            self.assertIn("Match feedback", buttons)
            self.assertEqual(conn.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0], 0)
            # Control parts remain deliverable while automatic delivery is deferred.
            seen_card = False
            while part := claim_part(
                conn, NOW, settings.config, allow_alerts=False, allow_digests=False
            ):
                seen_card |= part.part_id == card[3]
                complete_part(conn, part, 100 + part.part_index, NOW)
            self.assertTrue(seen_card)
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
            context = ApplicationContext(
                vacancy_id=value.vacancy_id,
                vacancy_version=1,
                content=source_content_reference("C++ engineering", "https://hirify.me/jobs/42"),
                fetched_at=NOW,
            )
            conn.execute(
                "INSERT INTO application_contexts VALUES(%s,%s,%s)",
                (value.vacancy_id, 1, Jsonb(context.model_dump(mode="json"))),
            )
            prepare = intake_helpers.AssistantIntakeTests.update(self, 3, None).model_copy(
                update={
                    "callback_id": "prepare",
                    "callback_data": buttons["Prepare CV"]["callback_data"],
                }
            )
            self.assertTrue(persist_bot_update(conn, prepare, settings.config, NOW))
            panel = conn.execute(
                "SELECT reply_markup FROM outbound_parts WHERE purpose='preparation' ORDER BY created_at DESC LIMIT 1"
            ).fetchone()[0]
            generate = next(
                b for row in panel["inline_keyboard"] for b in row if b["text"] == "Generate PDF"
            )
            update = prepare.model_copy(
                update={
                    "update_id": 4,
                    "callback_id": "generate",
                    "callback_data": generate["callback_data"],
                }
            )
            self.assertTrue(persist_bot_update(conn, update, settings.config, NOW))
            self.assertEqual(conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0], 1)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='application.draft.requested'"
                ).fetchone()[0],
                1,
            )

    def test_lost_response_replay_reuses_the_same_card_and_checkpoint(self):
        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, action = self.setup_task(conn)
            outcome = self.apply(conn, settings, claim, action)
            self.assertEqual(outcome.get("state"), "applied", outcome)
        with self.role_connection("telegram_bot") as conn:
            again = self.apply(conn, settings, claim, action)
            self.assertEqual(again, outcome)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE assistant_role LIKE 'card:%'"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM assistant_actions WHERE outcome IS NOT NULL"
                ).fetchone()[0],
                1,
            )

    def test_ambiguous_company_requires_clarification_without_a_card(self):
        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, action = self.setup_task(conn)
            other = value.model_copy(update={"vacancy_id": uuid4()})
            LiveNotificationProcessor(settings.config).handle(conn, live_evaluation_event(other))
            outcome = self.apply(conn, settings, claim, action)
            self.assertEqual(outcome.get("state"), "needs_clarification", outcome)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE assistant_role LIKE 'card:%'"
                ).fetchone()[0],
                0,
            )

    def test_missing_job_requires_clarification(self):
        with self.role_connection("telegram_bot") as conn:
            settings, _, claim, action = self.setup_task(conn, query="No such company")
            outcome = self.apply(conn, settings, claim, action)
            self.assertEqual(outcome.get("state"), "needs_clarification", outcome)

    def test_forged_action_cannot_target_a_different_job(self):
        with self.role_connection("telegram_bot") as conn:
            settings, _, claim, action = self.setup_task(conn)
            result = self.apply(conn, settings, claim, action.model_copy(update={"query": "Other"}))
            self.assertIn("action_error", result)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE assistant_role LIKE 'card:%'"
                ).fetchone()[0],
                0,
            )

    def test_tracking_url_resolves_the_saved_job(self):
        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, action = self.setup_task(
                conn, url="https://careers.example.test/jobs/42?utm_source=chat#apply"
            )
            outcome = self.apply(conn, settings, claim, action)
            self.assertEqual(outcome.get("state"), "applied", outcome)
            self.assertEqual(
                outcome["vacancy_refs"],
                [{"vacancy_id": str(value.vacancy_id), "vacancy_version": 1}],
            )

    def test_exact_version_is_preserved_after_a_new_evaluation(self):
        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, _ = self.setup_task(conn)
            action = AssistantPlan.model_validate_json(
                json.dumps(
                    {
                        "actions": [
                            {
                                "kind": "send_job_card",
                                "key": "card",
                                "vacancy_id": str(value.vacancy_id),
                                "vacancy_version": 1,
                            }
                        ]
                    }
                )
            ).actions[0]
            # Pin the target before any side effects; this fixture replaces an unused plan.
            conn.execute(
                "UPDATE assistant_tasks SET plan=%s WHERE task_id=%s",
                (Jsonb(AssistantPlan(actions=[action]).model_dump(mode="json")), claim.task_id),
            )
            newer = value.model_copy(
                update={"vacancy_version": 2, "evaluated_at": NOW + timedelta(seconds=1)}
            )
            LiveNotificationProcessor(settings.config).handle(conn, live_evaluation_event(newer))
            outcome = self.apply(conn, settings, claim, action)
            self.assertEqual(outcome.get("state"), "applied", outcome)
            target = conn.execute(
                "SELECT target FROM action_tokens WHERE action='select'"
            ).fetchone()[0]
            self.assertEqual(target["vacancy_version"], 1)

    def test_wrong_owner_cannot_queue_a_card(self):
        with self.role_connection("telegram_bot") as conn:
            settings, _, claim, action = self.setup_task(conn)
            result = self.apply(
                conn, settings, claim.model_copy(update={"owner_id": "other"}), action
            )
            self.assertIn("action_error", result)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE assistant_role LIKE 'card:%'"
                ).fetchone()[0],
                0,
            )

    def test_followup_context_preserves_job_identity_and_card_reply_anchor(self):
        from job_watcher.telegram_bot.assistant_repository import complete_assistant_task

        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, action = self.setup_task(conn)
            outcome = self.apply(conn, settings, claim, action)
            self.assertEqual(outcome.get("state"), "applied", outcome)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=777 WHERE assistant_role='card:card:0'"
            )
            complete_assistant_task(conn, claim, {"actions": {action.key: outcome}}, {}, NOW)
            update = intake_helpers.AssistantIntakeTests.update(
                self, 5, "Send the same job card again", reply_to_message_id=777
            )
            persist_bot_update(conn, update, settings.config, NOW)
            followup = claim_assistant_task(conn, settings.config, NOW)
            data = service_query(
                conn,
                settings,
                {
                    "operation": "conversation",
                    "arguments": {"claim": followup.model_dump(mode="json")},
                },
                NOW,
            )
            self.assertEqual(data["history"][-1].get("vacancy_refs"), outcome["vacancy_refs"])
            anchor = data["reply_anchor"]["entries"][0]
            self.assertEqual(anchor["vacancy_id"], str(value.vacancy_id))
            self.assertEqual(anchor["vacancy_version"], 1)

    def test_already_alerted_job_can_be_requested_without_changing_automatic_history(self):
        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, action = self.setup_task(conn)
            delivery_id = uuid4()
            conn.execute(
                "INSERT INTO deliveries(delivery_id,owner_id,vacancy_id,vacancy_version,delivery_kind,transport) VALUES(%s,%s,%s,1,'urgent','telegram')",
                (delivery_id, settings.config.owner_id, value.vacancy_id),
            )
            outcome = self.apply(conn, settings, claim, action)
            self.assertEqual(outcome.get("state"), "applied", outcome)
            self.assertEqual(
                conn.execute("SELECT delivery_id FROM deliveries").fetchall(), [(delivery_id,)]
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 0)

    def test_oversized_untrusted_card_stays_bounded_html_with_a_working_selector(self):
        from job_watcher.telegram_bot.rich_text import utf16_size
        from tests.unit.test_telegram_cards import VisibleHTML

        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, action = self.setup_task(conn)
            value = value.model_copy(
                update={
                    "vacancy_version": 2,
                    "facts": value.facts.model_copy(
                        update={"company": "Example & Co <script>" + "😀 & " * 2400}
                    ),
                }
            )
            LiveNotificationProcessor(settings.config).handle(conn, live_evaluation_event(value))
            result = self.apply(conn, settings, claim, action)
            self.assertEqual(result.get("state"), "applied", result)
            parts = conn.execute(
                "SELECT body,reply_markup,entry_map FROM outbound_parts WHERE assistant_role LIKE 'card:%' ORDER BY part_index"
            ).fetchall()
            self.assertGreater(len(parts), 1)
            for body, _, entries in parts:
                self.assertLessEqual(
                    utf16_size(body), settings.config.delivery_limits.max_utf16_units
                )
                parser = VisibleHTML()
                parser.feed(body)
                self.assertEqual(parser.stack, [])
                self.assertNotIn("<script>", body)
                self.assertEqual(entries[0]["vacancy_version"], 2)
            self.assertIn("Prepare CV", str(parts[-1][1]))

    def test_assistant_worker_executes_the_card_action_and_reports_queued_delivery(self):
        from pathlib import Path
        import tempfile
        from job_watcher.dashboard.assistant_worker import run_assistant_once
        from job_watcher.telegram_bot.assistant_commands import handle_assistant_command

        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, action = self.setup_task(conn)
            # Resume the durable saved plan after a worker lease expires.
            conn.execute(
                "UPDATE assistant_tasks SET lease_until=%s WHERE task_id=%s",
                (NOW - timedelta(seconds=1), claim.task_id),
            )
        case = self

        class Bridge:
            def command(self, name, payload=None):
                with case.role_connection("telegram_bot") as conn:
                    return handle_assistant_command(conn, settings.config, name, payload, NOW)

            def invoke(self, service, operation, payload=None):
                if service != "telegram_bot":
                    return {"unavailable": True}
                with case.role_connection(service) as conn:
                    return service_query(
                        conn, settings, {"operation": operation, "arguments": payload or {}}, NOW
                    )

        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(run_assistant_once(Path(directory), bridge=Bridge()))
        with self.role_connection("telegram_bot") as conn:
            state, result = conn.execute(
                "SELECT state,result FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
            ).fetchone()
            self.assertEqual(state, "applied", result)
            self.assertIn("Job card queued", result["text"])
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE assistant_role LIKE 'card:%'"
                ).fetchone()[0],
                1,
            )

    def test_displayed_resolved_application_url_can_find_the_job(self):
        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, action = self.setup_task(
                conn, url="https://employer.example.test/apply/42?utm_source=chat"
            )
            conn.execute(
                "INSERT INTO application_link_requests(request_id,owner_id,vacancy_id,vacancy_version,canonical_url,payload,result,requested_at) VALUES(%s,%s,%s,1,%s,%s,%s,%s)",
                (
                    uuid4(),
                    settings.config.owner_id,
                    value.vacancy_id,
                    value.application_url,
                    Jsonb({}),
                    Jsonb(
                        {
                            "status": "resolved",
                            "destination_url": "https://employer.example.test/apply/42",
                        }
                    ),
                    NOW,
                ),
            )
            outcome = self.apply(conn, settings, claim, action)
            self.assertEqual(outcome.get("state"), "applied", outcome)
            self.assertEqual(outcome["vacancy_refs"][0]["vacancy_id"], str(value.vacancy_id))

    def test_reply_to_card_keeps_its_job_after_source_button_edit(self):
        from job_watcher.telegram_bot.application_links import _queue_card_edit

        with self.role_connection("telegram_bot") as conn:
            settings, value, claim, action = self.setup_task(conn)
            outcome = self.apply(conn, settings, claim, action)
            self.assertEqual(outcome.get("state"), "applied", outcome)
            part_id, markup = conn.execute(
                "SELECT part_id,reply_markup FROM outbound_parts WHERE assistant_role='card:card:0'"
            ).fetchone()
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=777 WHERE part_id=%s",
                (part_id,),
            )
            _queue_card_edit(conn, settings.config, part_id, markup, NOW + timedelta(seconds=1))
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=777 WHERE target_part_id=%s",
                (part_id,),
            )
            followup = claim.model_copy(update={"reply_to_message_id": 777})
            context = service_query(
                conn,
                settings,
                {
                    "operation": "conversation",
                    "arguments": {"claim": followup.model_dump(mode="json")},
                },
                NOW,
            )
            entries = context["reply_anchor"]["entries"] or []
            self.assertEqual(len(entries), 1, context["reply_anchor"])
            self.assertEqual(entries[0]["vacancy_id"], str(value.vacancy_id))
