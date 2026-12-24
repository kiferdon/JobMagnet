"""A completed interaction must retain its own physical target across later work."""

from datetime import timedelta
from tests.integration.support import ServiceCase
from tests.integration import test_interaction_cleanup as helpers
from tests.integration.test_digests import NOW
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.feedback import prompt_free_feedback
from job_watcher.telegram_bot.preparation_repository import (
    prepare_vacancy,
    session_row,
    plan_preparation_update,
)
from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
from job_watcher.telegram_bot.interaction_cleanup import retire_part
from job_watcher.telegram_bot.api import BotUpdate


class FeedbackCleanupRaceTests(ServiceCase):
    prepare = helpers.InteractionCleanupTests.prepare
    accept = helpers.InteractionCleanupTests.accept
    setup_selection = helpers.InteractionCleanupTests.setup_selection
    callback = helpers.InteractionCleanupTests.callback
    seed_session = helpers.InteractionCleanupTests.seed_session

    def newer_panel_case(self, cancel):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value, origin, _ = self.setup_selection(conn, config)
            ident = prepare_vacancy(
                conn, config, value.vacancy_id, 1, origin, NOW, show_anchor=False
            )
            session = session_row(conn, ident, config)
            prompt = prompt_free_feedback(conn, session, config, NOW)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=701 WHERE part_id=%s",
                (prompt,),
            )
            newer = plan_preparation_update(conn, ident, config, NOW, force_new=True)
            if cancel:
                token = conn.execute(
                    "SELECT token FROM action_tokens WHERE control_part_id=%s AND action='dismiss'",
                    (prompt,),
                ).fetchone()[0]
                update = self.callback("a:" + token, 70).model_copy(update={"message_id": 701})
            else:
                update = BotUpdate(
                    update_id=70,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    reply_to_message_id=701,
                    text="Wrong location.",
                )
            self.assertTrue(persist_bot_update(conn, update, config, NOW))
            self.assertIsNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s", (newer,)
                ).fetchone()[0]
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT cleanup_requested_at FROM outbound_parts WHERE part_id=%s", (prompt,)
                ).fetchone()[0]
            )

    def test_cancel_old_feedback_does_not_close_later_preparation(self):
        self.newer_panel_case(True)

    def test_save_old_feedback_does_not_close_later_preparation(self):
        self.newer_panel_case(False)

    def test_fallback_panel_deletion_keeps_physical_id_after_reopening(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            session = self.seed_session(conn, config)
            plan_preparation_update(conn, session["session_id"], config, NOW)
            edit = claim_part(conn, NOW, config)
            self.assertEqual(edit.operation, "edit")
            complete_part(conn, edit, 702, NOW)  # edit fallback sent a new message
            retire_part(conn, session["anchor_part_id"], config, NOW)
            newer = plan_preparation_update(
                conn, session["session_id"], config, NOW, force_new=True
            )
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=703 WHERE part_id=%s",
                (newer,),
            )
            conn.execute(
                "UPDATE preparation_sessions SET anchor_message_id=703 WHERE session_id=%s",
                (session["session_id"],),
            )
            deletion = claim_part(conn, NOW, config)
            self.assertEqual((deletion.operation, deletion.target_message_id), ("delete", 702))

    def test_late_old_edit_completion_does_not_change_new_panel_identity(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            session = self.seed_session(conn, config)
            plan_preparation_update(conn, session["session_id"], config, NOW)
            old_edit = claim_part(conn, NOW, config)
            plan_preparation_update(conn, session["session_id"], config, NOW, force_new=True)
            self.assertIsNone(session_row(conn, session["session_id"], config)["anchor_message_id"])
            complete_part(conn, old_edit, 704, NOW)
            self.assertIsNone(session_row(conn, session["session_id"], config)["anchor_message_id"])

    def test_existing_fallback_identity_is_captured_before_reopening(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            session = self.seed_session(conn, config)
            # An older build kept the replacement identity only on the session.
            retire_part(conn, session["anchor_part_id"], config, NOW)
            newer = plan_preparation_update(
                conn, session["session_id"], config, NOW, force_new=True
            )
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=706 WHERE part_id=%s",
                (newer,),
            )
            deletion = claim_part(conn, NOW, config)
            self.assertEqual((deletion.operation, deletion.target_message_id), ("delete", 9000))

    def test_cancel_identifies_delivered_prompt_after_lost_send_confirmation(self):
        from job_watcher.telegram_bot.delivery import recover_sending_parts

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            session = self.seed_session(conn, config)
            prompt = prompt_free_feedback(conn, session, config, NOW)
            sending = claim_part(conn, NOW, config)
            self.assertEqual(sending.part_id, prompt)
            later = NOW + timedelta(minutes=5)
            recover_sending_parts(conn, later, config)
            token = conn.execute(
                "SELECT token FROM action_tokens WHERE control_part_id=%s AND action='dismiss'",
                (prompt,),
            ).fetchone()[0]
            update = self.callback("a:" + token, 71).model_copy(update={"message_id": 705})
            persist_bot_update(conn, update, config, later)
            targets = []
            for _ in range(3):
                deletion = claim_part(conn, later, config)
                if deletion is None:
                    break
                self.assertEqual(deletion.operation, "delete")
                targets.append(deletion.target_message_id)
                complete_part(conn, deletion, deletion.target_message_id, later)
            self.assertIn(705, targets)
