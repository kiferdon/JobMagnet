from tests.integration.support import ServiceCase
from tests.integration import test_document_delivery as helpers
from tests.integration.test_digests import NOW

from job_watcher.contracts.applications import DraftProgress
from job_watcher.telegram_bot.preparation_repository import session_row
from job_watcher.telegram_bot.preparation_actions import handle_session_action
from job_watcher.telegram_bot.api import BotUpdate
from job_watcher.telegram_bot.control import persist_bot_update


class CvAnswerDatabaseTests(ServiceCase):
    prepare = helpers.DocumentDeliveryTests.prepare
    accept = helpers.DocumentDeliveryTests.accept
    setup_selection = helpers.DocumentDeliveryTests.setup_selection
    callback = helpers.DocumentDeliveryTests.callback
    seed_job = helpers.DocumentDeliveryTests.seed_job
    ingest = helpers.DocumentDeliveryTests.ingest

    def test_legacy_revision_reply_executes_once_with_assistant_enabled(self):
        from job_watcher.config_assistant import AssistantSettings

        config = self.prepare().config.model_copy(
            update={"assistant": AssistantSettings(enabled=True)}
        )
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, helpers.DocumentDeliveryTests.completed(self, request))
            session = session_row(conn, request.session_id, config)
            self.assertTrue(
                handle_session_action(
                    conn, "revision", {"job_id": str(request.job_id)}, session, config, NOW
                )
            )
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=555 WHERE preparation_role='revision'"
            )
            update = BotUpdate(
                update_id=100,
                sender_id=123456,
                chat_id=123456,
                chat_type="private",
                text="Shorten the summary",
                reply_to_message_id=555,
            )
            self.assertTrue(persist_bot_update(conn, update, config, NOW))
            self.assertFalse(persist_bot_update(conn, update, config, NOW))
            self.assertEqual(conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM assistant_tasks").fetchone()[0], 0)

    def test_reload_uses_latest_compatible_template_but_saved_retry_keeps_old_version(self):
        from job_watcher.telegram_bot.preparation_repository import request_draft

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            identity = request.model_dump(include={"owner_id", "session_id", "job_id", "revision"})
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **identity,
                    state_version=1,
                    state="waiting_information",
                    error_code="resume_template_needs_baseline",
                ),
            )
            conn.execute(
                "UPDATE resume_catalog SET templates=jsonb_set(templates,'{0,version}','5')"
            )
            saved = request_draft(conn, request.session_id, config, NOW, new_revision=True)
            self.assertEqual(saved.template_version, 4)
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **saved.model_dump(include={"owner_id", "session_id", "job_id", "revision"}),
                    state_version=1,
                    state="waiting_information",
                    error_code="resume_template_needs_baseline",
                ),
            )
            fresh = request_draft(
                conn, request.session_id, config, NOW, new_revision=True, refresh_inputs=True
            )
            self.assertEqual(fresh.template_version, 5)
            self.assertTrue(fresh.refresh_inputs)
            self.assertEqual(fresh.context, request.context)
            self.assertEqual(session_row(conn, request.session_id, config)["template_version"], 5)

    def test_template_setup_failure_never_asks_for_candidate_answers(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            identity = request.model_dump(include={"owner_id", "session_id", "job_id", "revision"})
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **identity,
                    state_version=1,
                    state="waiting_information",
                    error_code="resume_template_needs_baseline",
                ),
            )
            anchor = conn.execute(
                "SELECT body,reply_markup FROM outbound_parts WHERE session_id=%s "
                "AND operation='edit' AND state='pending'",
                (request.session_id,),
            ).fetchone()
            self.assertNotIn("Waiting for your answers", anchor[0])
            self.assertIn("compiler", anchor[0].lower())
            callbacks = [
                button["callback_data"][2:]
                for row in anchor[1]["inline_keyboard"]
                for button in row
                if "callback_data" in button
            ]
            actions = conn.execute(
                "SELECT action FROM action_tokens WHERE token=ANY(%s)", (callbacks,)
            ).fetchall()
            self.assertNotIn(("answer_questions",), actions)
            session = session_row(conn, request.session_id, config)
            self.assertFalse(
                handle_session_action(
                    conn, "answer_questions", {"job_id": str(request.job_id)}, session, config, NOW
                )
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM cv_question_prompts").fetchone()[0], 0
            )

    def test_an_older_revision_cannot_reopen_questions_during_a_new_setup_failure(self):
        from job_watcher.telegram_bot.preparation_repository import request_draft
        from job_watcher.telegram_bot.resume_questions import unanswered_questions

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            identity = request.model_dump(include={"owner_id", "session_id", "job_id", "revision"})
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **identity,
                    state_version=1,
                    state="waiting_information",
                    error_code="writer_needs_information",
                    questions=["Which date is correct?"],
                ),
            )
            next_request = request_draft(conn, request.session_id, config, NOW, new_revision=True)
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **next_request.model_dump(
                        include={"owner_id", "session_id", "job_id", "revision"}
                    ),
                    state_version=1,
                    state="waiting_information",
                    error_code="resume_template_needs_baseline",
                ),
            )
            self.assertEqual(
                unanswered_questions(conn, session_row(conn, request.session_id, config)), []
            )
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **next_request.model_dump(
                        include={"owner_id", "session_id", "job_id", "revision"}
                    ),
                    state_version=2,
                    state="waiting_access",
                    error_code="writer_daily_budget",
                ),
            )
            self.assertEqual(
                unanswered_questions(conn, session_row(conn, request.session_id, config)), []
            )

    def test_questions_remain_answerable_during_budget_wait_and_reply_closes_prompt(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            identity = request.model_dump(include={"owner_id", "session_id", "job_id", "revision"})
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **identity,
                    state_version=1,
                    state="waiting_information",
                    questions=["Which C++ standard do you use?"],
                    error_code="writer_needs_information",
                ),
            )
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **identity,
                    state_version=2,
                    state="waiting_access",
                    error_code="writer_daily_budget",
                ),
            )
            session = session_row(conn, request.session_id, config)
            self.assertTrue(
                handle_session_action(
                    conn, "answer_questions", {"job_id": str(request.job_id)}, session, config, NOW
                )
            )
            prompt = conn.execute(
                "SELECT part_id,body FROM outbound_parts WHERE preparation_role='cv_questions'"
            ).fetchone()
            self.assertIn("Which C++ standard", prompt[1])
            self.assertIn("confirm", prompt[1].lower())
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=901 WHERE part_id=%s",
                (prompt[0],),
            )
            reply = BotUpdate(
                update_id=50,
                sender_id=123456,
                chat_id=123456,
                chat_type="private",
                reply_to_message_id=901,
                text="I use C++20 professionally.",
            )
            self.assertTrue(persist_bot_update(conn, reply, config, NOW))
            self.assertFalse(
                persist_bot_update(conn, reply.model_copy(update={"update_id": 51}), config, NOW)
            )
            latest = conn.execute(
                "SELECT request FROM preparation_jobs ORDER BY revision DESC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(latest["revision"], 2)
            self.assertEqual(latest["owner_answers"][0]["text"], reply.text)
            self.assertTrue(latest["owner_answers"][0]["confirmed"])
            self.assertIsNotNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s", (prompt[0],)
                ).fetchone()[0]
            )

    def test_partial_answer_does_not_hide_a_question_the_writer_asks_again(self):
        import json
        from job_watcher.contracts.applications import DraftRequestV2
        from job_watcher.telegram_bot.resume_questions import unanswered_questions

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            identity = request.model_dump(include={"owner_id", "session_id", "job_id", "revision"})
            questions = ["Which C++ standard?", "What is your work authorization?"]
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **identity,
                    state_version=1,
                    state="waiting_information",
                    questions=questions,
                    error_code="writer_needs_information",
                ),
            )
            session = session_row(conn, request.session_id, config)
            handle_session_action(
                conn, "answer_questions", {"job_id": str(request.job_id)}, session, config, NOW
            )
            part = conn.execute(
                "SELECT part_id FROM outbound_parts WHERE preparation_role='cv_questions'"
            ).fetchone()[0]
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=902 WHERE part_id=%s",
                (part,),
            )
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=60,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    reply_to_message_id=902,
                    text="C++20.",
                ),
                config,
                NOW,
            )
            raw = conn.execute(
                "SELECT request FROM preparation_jobs ORDER BY revision DESC LIMIT 1"
            ).fetchone()[0]
            revision = DraftRequestV2.model_validate_json(json.dumps(raw))
            next_identity = revision.model_dump(
                include={"owner_id", "session_id", "job_id", "revision"}
            )
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **next_identity,
                    state_version=1,
                    state="waiting_information",
                    questions=[questions[1]],
                    error_code="writer_needs_information",
                ),
            )
            self.assertEqual(
                unanswered_questions(conn, session_row(conn, request.session_id, config)),
                [questions[1]],
            )
            self.ingest(
                conn,
                config,
                DraftProgress(
                    **next_identity,
                    state_version=2,
                    state="waiting_access",
                    error_code="writer_daily_budget",
                ),
            )
            self.assertEqual(
                unanswered_questions(conn, session_row(conn, request.session_id, config)),
                [questions[1]],
            )
