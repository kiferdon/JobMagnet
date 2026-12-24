"""Free text is bound to its prompt and completed dialogs retire durably."""

from tests.integration.support import ServiceCase
from tests.integration import test_interaction_cleanup as cleanup_helpers
from tests.integration import test_document_delivery as doc_helpers
from tests.integration.test_digests import NOW, scored
from job_watcher.telegram_bot.api import BotUpdate
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.preparation_repository import session_row, action, prepare_vacancy


class FreeFeedbackTests(ServiceCase):
    prepare = cleanup_helpers.InteractionCleanupTests.prepare
    accept = cleanup_helpers.InteractionCleanupTests.accept
    setup_selection = cleanup_helpers.InteractionCleanupTests.setup_selection
    callback = cleanup_helpers.InteractionCleanupTests.callback
    seed_session = cleanup_helpers.InteractionCleanupTests.seed_session
    seed_job = doc_helpers.DocumentDeliveryTests.seed_job
    completed = doc_helpers.DocumentDeliveryTests.completed
    ingest = doc_helpers.DocumentDeliveryTests.ingest

    def reply(self, message_id, text, number=20, **updates):
        return BotUpdate(
            update_id=number,
            sender_id=123456,
            chat_id=123456,
            chat_type="private",
            reply_to_message_id=message_id,
            text=text,
            **updates,
        )

    def test_alert_feedback_opens_only_one_free_text_prompt(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value, origin, _ = self.setup_selection(conn, config)
            token = action(
                conn,
                config,
                "select_feedback",
                NOW,
                origin_part_id=origin,
                target=value.model_dump(mode="json"),
            )
            self.assertTrue(persist_bot_update(conn, self.callback(token), config, NOW))
            rows = conn.execute(
                "SELECT preparation_role,body,reply_markup FROM outbound_parts WHERE purpose='preparation'"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "feedback")
            self.assertIn("own words", rows[0][1])
            self.assertTrue(rows[0][2]["force_reply"])
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM action_tokens WHERE action='feedback_reason'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0], 0)

    def test_socket_prompt_reply_and_delete_preserves_feedback_and_owner_message(self):
        from tests.http_bot import HttpBotServer
        from job_watcher.telegram_bot.feedback import prompt_free_feedback, export_feedback
        from job_watcher.telegram_bot.delivery_repository import claim_part
        from job_watcher.telegram_bot.delivery import (
            perform_outbound,
            mark_part_outcome,
            SendOutcome,
        )

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn, HttpBotServer() as server:
            session = self.seed_session(conn, config)
            prompt_free_feedback(conn, session, config, NOW)
            prompt = claim_part(conn, NOW, config)
            client = server.client()
            sent = perform_outbound(prompt, client, config)
            mark_part_outcome(
                conn, prompt, SendOutcome(kind="sent", message_id=sent.message_id), NOW, config
            )
            self.assertEqual(len(server.messages), 1)
            persist_bot_update(
                conn, self.reply(sent.message_id, "Wrong location for me.", 60), config, NOW
            )
            # Prompt and the unused preparation panel are independent exact targets.
            for _ in range(2):
                deletion = claim_part(conn, NOW, config)
                self.assertEqual(deletion.operation, "delete")
                result = perform_outbound(deletion, client, config)
                mark_part_outcome(
                    conn,
                    deletion,
                    SendOutcome(
                        kind="sent",
                        message_id=result.message_id,
                        cleanup_outcome=result.cleanup_outcome,
                    ),
                    NOW,
                    config,
                )
            self.assertEqual(
                {item["message_id"] for item in server.deletions}, {sent.message_id, 9000}
            )
            self.assertEqual(len(server.messages), 1)
            self.assertEqual(
                export_feedback(conn, config.owner_id)[0]["text"], "Wrong location for me."
            )

    def test_feedback_reply_is_verbatim_and_prompt_is_retired_without_confirmation_noise(self):
        from job_watcher.telegram_bot.feedback import prompt_free_feedback, export_feedback

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            session = self.seed_session(conn, config)
            part = prompt_free_feedback(conn, session, config, NOW)
            self.assertEqual(prompt_free_feedback(conn, session, config, NOW), part)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=501 WHERE part_id=%s",
                (part,),
            )
            before = conn.execute(
                "SELECT count(*) FROM outbound_parts WHERE operation='send'"
            ).fetchone()[0]
            text = "Не подходит: требуется переезд.\nI want remote C++, not this role.  "
            self.assertTrue(persist_bot_update(conn, self.reply(501, text), config, NOW))
            self.assertFalse(persist_bot_update(conn, self.reply(501, text, 21), config, NOW))
            rows = export_feedback(conn, config.owner_id)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["text"], text)
            self.assertNotIn("reason", rows[0])
            self.assertIsNotNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s", (part,)
                ).fetchone()[0]
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE operation='send'"
                ).fetchone()[0],
                before,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.match-feedback.recorded'"
                ).fetchone()[0],
                1,
            )

    def test_wrong_reply_and_cancel_never_save_feedback(self):
        from job_watcher.telegram_bot.feedback import prompt_free_feedback, export_feedback

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            session = self.seed_session(conn, config)
            part = prompt_free_feedback(conn, session, config, NOW)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=502 WHERE part_id=%s",
                (part,),
            )
            self.assertFalse(persist_bot_update(conn, self.reply(999, "wrong thread"), config, NOW))
            wrong = self.reply(502, "forged", 21).model_copy(update={"sender_id": 999})
            self.assertFalse(persist_bot_update(conn, wrong, config, NOW))
            token = conn.execute(
                "SELECT token FROM action_tokens WHERE control_part_id=%s AND action='dismiss'",
                (part,),
            ).fetchone()[0]
            self.assertTrue(persist_bot_update(conn, self.callback("a:" + token, 22), config, NOW))
            self.assertFalse(
                persist_bot_update(conn, self.reply(502, "late reply", 23), config, NOW)
            )
            self.assertEqual(export_feedback(conn, config.owner_id), [])

    def test_all_recorded_profiles_stay_pinned_after_reranking_and_feedback_can_be_replaced(self):
        from job_watcher.telegram_bot.feedback import prompt_free_feedback, export_feedback

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value = scored("0.7")
            other = value.profile_results[0].model_copy(
                update={"profile_id": "backend", "profile_version": 4}
            )
            value = value.model_copy(update={"profile_results": [*value.profile_results, other]})
            config = config.model_copy(
                update={
                    "profiles": [
                        config.profiles[0],
                        config.profiles[0].model_copy(update={"id": "backend", "version": 4}),
                    ]
                }
            )
            self.accept(conn, config, value)
            ident = prepare_vacancy(conn, config, value.vacancy_id, 1, None, NOW, show_anchor=False)
            session = session_row(conn, ident, config)
            part = prompt_free_feedback(conn, session, config, NOW)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=503 WHERE part_id=%s",
                (part,),
            )
            self.accept(conn, config, scored("0.99", vacancy_id=value.vacancy_id, version=2))
            persist_bot_update(
                conn, self.reply(503, "Both matches miss my requirements."), config, NOW
            )
            row = export_feedback(conn, config.owner_id)[0]
            self.assertEqual(
                {(p["profile_id"], p["profile_version"]) for p in row["profile_versions"]},
                {(value.profile_results[0].profile_id, 1), ("backend", 4)},
            )
            self.assertEqual(row["vacancy_version"], 1)
            part2 = prompt_free_feedback(conn, session, config, NOW)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=504 WHERE part_id=%s",
                (part2,),
            )
            persist_bot_update(
                conn, self.reply(504, "Correction: the location is acceptable.", 21), config, NOW
            )
            updated = export_feedback(conn, config.owner_id)[0]
            self.assertEqual(updated["feedback_id"], row["feedback_id"])
            self.assertEqual(updated["revision"], 2)

    def test_settings_and_changes_menus_retire_on_completion(self):
        from job_watcher.telegram_bot.preparation_actions import handle_session_action

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(request))
            session = session_row(conn, request.session_id, config)
            handle_session_action(conn, "settings", {}, session, config, NOW)
            menu = conn.execute(
                "SELECT part_id,reply_markup FROM outbound_parts WHERE preparation_role='settings'"
            ).fetchone()
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=505 WHERE part_id=%s",
                (menu[0],),
            )
            token = menu[1]["inline_keyboard"][0][0]["callback_data"]
            persist_bot_update(conn, self.callback(token, 20), config, NOW)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s", (menu[0],)
                ).fetchone()[0]
            )
            self.assertFalse(persist_bot_update(conn, self.callback(token, 21), config, NOW))
            handle_session_action(
                conn, "changes", {"job_id": str(request.job_id)}, session, config, NOW
            )
            report = conn.execute(
                "SELECT part_id,reply_markup FROM outbound_parts WHERE preparation_role='changes'"
            ).fetchone()
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=506 WHERE part_id=%s",
                (report[0],),
            )
            done = report[1]["inline_keyboard"][0][0]["callback_data"]
            persist_bot_update(conn, self.callback(done, 22), config, NOW)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s", (report[0],)
                ).fetchone()[0]
            )

    def finish_pdf(self, conn, config, request):
        from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
        from job_watcher.telegram_bot.delivery import mark_part_outcome, SendOutcome

        for _ in range(10):
            claim = claim_part(conn, NOW, config)
            self.assertIsNotNone(claim)
            if claim.operation == "document":
                mark_part_outcome(
                    conn, claim, SendOutcome(kind="sent", message_id=600), NOW, config
                )
                return claim
            complete_part(conn, claim, 20, NOW)
        self.fail("No PDF was claimable")

    def test_delivered_pdf_keeps_the_vacancy_card_and_its_controls_working(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(request))
            status = conn.execute(
                "SELECT part_id,reply_markup FROM outbound_parts WHERE operation='edit' ORDER BY created_at LIMIT 1"
            ).fetchone()
            old_control = status[1]["inline_keyboard"][-2][0]["callback_data"]
            claim = self.finish_pdf(conn, config, request)
            session = session_row(conn, request.session_id, config)
            # CV files reply to the vacancy card, so delivery keeps it and only refreshes it.
            self.assertEqual(
                conn.execute(
                    "SELECT reply_part_id FROM outbound_parts WHERE part_id=%s", (claim.part_id,)
                ).fetchone()[0],
                session["anchor_part_id"],
            )
            self.assertIsNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s",
                    (session["anchor_part_id"],),
                ).fetchone()[0]
            )
            self.assertIn(
                "PDF deliver",
                conn.execute(
                    "SELECT body FROM outbound_parts WHERE session_id=%s AND operation='edit' AND state='pending' ORDER BY created_at DESC LIMIT 1",
                    (request.session_id,),
                ).fetchone()[0],
            )
            # The kept card's buttons stay usable, e.g. closing it explicitly.
            self.assertTrue(persist_bot_update(conn, self.callback(old_control, 30), config, NOW))
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE operation='delete' AND target_part_id IN (SELECT part_id FROM outbound_parts WHERE preparation_role='result' OR purpose!='preparation')"
                ).fetchone()[0],
                0,
            )

    def test_revision_reply_removes_prompt_and_keeps_the_vacancy_card_after_pdf(self):
        from job_watcher.telegram_bot.preparation_actions import handle_session_action

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(request))
            self.finish_pdf(conn, config, request)
            session = session_row(conn, request.session_id, config)
            target = {"job_id": str(request.job_id)}
            handle_session_action(conn, "revision", target, session, config, NOW)
            handle_session_action(conn, "revision", target, session, config, NOW)
            prompt = conn.execute(
                "SELECT part_id,reply_part_id FROM outbound_parts WHERE preparation_role='revision'"
            ).fetchall()
            self.assertEqual(len(prompt), 1)
            self.assertEqual(prompt[0][1], session["anchor_part_id"])
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=601 WHERE part_id=%s",
                (prompt[0][0],),
            )
            self.assertTrue(
                persist_bot_update(conn, self.reply(601, "Shorten the summary", 31), config, NOW)
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s",
                    (prompt[0][0],),
                ).fetchone()[0]
            )
            new = session_row(conn, request.session_id, config)
            self.assertEqual(new["anchor_part_id"], session["anchor_part_id"])
            self.assertEqual(new["generation_state"], "queued")
            # Downloading the earlier PDF must not retire this newer revision's panel.
            handle_session_action(conn, "retrieve", target, new, config, NOW)
            self.finish_pdf(conn, config, request)
            self.assertIsNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s",
                    (new["anchor_part_id"],),
                ).fetchone()[0]
            )

    def test_empty_and_oversized_feedback_keeps_prompt_and_withdrawal_is_explicit(self):
        from job_watcher.telegram_bot.feedback import prompt_free_feedback, export_feedback

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            session = self.seed_session(conn, config)
            part = prompt_free_feedback(conn, session, config, NOW)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=602 WHERE part_id=%s",
                (part,),
            )
            for index, text in enumerate(["  \n", "x" * 4001], 40):
                self.assertFalse(
                    persist_bot_update(conn, self.reply(602, text, index), config, NOW)
                )
            self.assertIsNone(
                conn.execute(
                    "SELECT consumed_at FROM preparation_prompts WHERE part_id=%s", (part,)
                ).fetchone()[0]
            )
            persist_bot_update(conn, self.reply(602, "This is a good match.", 42), config, NOW)
            second = prompt_free_feedback(conn, session, config, NOW)
            token = conn.execute(
                "SELECT token FROM action_tokens WHERE control_part_id=%s AND action='withdraw_feedback'",
                (second,),
            ).fetchone()[0]
            persist_bot_update(conn, self.callback("a:" + token, 43), config, NOW)
            self.assertTrue(export_feedback(conn, config.owner_id)[0]["withdrawn"])
            self.assertIsNotNone(
                conn.execute(
                    "SELECT consumed_at FROM preparation_prompts WHERE part_id=%s", (second,)
                ).fetchone()[0]
            )

    def test_settings_waits_for_supported_selection_and_done_clears_all_report_parts(self):
        from job_watcher.telegram_bot.preparation_actions import handle_session_action
        from job_watcher.telegram_bot.preparation_repository import queue_text

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(request))
            session = session_row(conn, request.session_id, config)
            handle_session_action(conn, "settings", {}, session, config, NOW)
            menu = conn.execute(
                "SELECT part_id FROM outbound_parts WHERE preparation_role='settings'"
            ).fetchone()[0]
            russian = conn.execute(
                "SELECT token FROM action_tokens WHERE control_part_id=%s AND action='language' AND target->>'language'='ru'",
                (menu,),
            ).fetchone()[0]
            persist_bot_update(conn, self.callback("a:" + russian, 50), config, NOW)
            self.assertIsNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s", (menu,)
                ).fetchone()[0]
            )
            handle_session_action(
                conn, "changes", {"job_id": str(request.job_id)}, session, config, NOW
            )
            report = conn.execute(
                "SELECT part_id,transient_group_id,reply_markup FROM outbound_parts WHERE preparation_role='changes'"
            ).fetchone()
            extra = queue_text(
                conn,
                config,
                session["session_id"],
                "More changes",
                NOW,
                role="changes",
                transient_group_id=report[1],
            )
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=603 WHERE part_id IN (%s,%s)",
                (report[0], extra),
            )
            persist_bot_update(
                conn,
                self.callback(report[2]["inline_keyboard"][0][0]["callback_data"], 51),
                config,
                NOW,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE transient_group_id=%s AND cleanup_requested_at IS NOT NULL",
                    (report[1],),
                ).fetchone()[0],
                2,
            )
