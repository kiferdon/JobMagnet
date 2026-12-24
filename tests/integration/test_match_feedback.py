"""Feedback and manual application assertions cannot alter matching or generation."""

from tests.integration.support import ServiceCase
from tests.integration import test_preparation as helpers
from tests.integration.test_digests import NOW


class MatchFeedbackTests(ServiceCase):
    prepare = helpers.PreparationTests.prepare
    accept = helpers.PreparationTests.accept
    setup_selection = helpers.PreparationTests.setup_selection

    def test_feedback_is_exact_version_idempotent_correctable_and_exportable(self):
        from job_watcher.telegram_bot.feedback import record_match_feedback, export_feedback

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value, _, _ = self.setup_selection(conn, config)
            snapshot = value.model_dump(mode="json")
            profile = snapshot["profile_results"][0]
            before = conn.execute("SELECT payload FROM evaluations").fetchall()
            ident = record_match_feedback(
                conn, config, snapshot, profile, "specialization", "", NOW
            )
            self.assertEqual(
                record_match_feedback(conn, config, snapshot, profile, "specialization", "", NOW),
                ident,
            )
            self.assertEqual(
                record_match_feedback(
                    conn, config, snapshot, profile, "evidence", "Bad evidence", NOW
                ),
                ident,
            )
            rows = export_feedback(conn, config.owner_id)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["reason"], "evidence")
            self.assertEqual(rows[0]["profile_version"], profile["profile_version"])
            self.assertEqual(conn.execute("SELECT payload FROM evaluations").fetchall(), before)
            with self.assertRaises(ValueError):
                record_match_feedback(
                    conn, config, snapshot, {**profile, "profile_version": 999}, "location", "", NOW
                )

    def test_only_explicit_applied_actions_change_application_state(self):
        from job_watcher.telegram_bot.feedback import set_applied
        from job_watcher.telegram_bot.preparation_repository import prepare_vacancy

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            value, part, _ = self.setup_selection(conn, config)
            prepare_vacancy(conn, config, value.vacancy_id, 1, part, NOW)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM manual_applications").fetchone()[0], 0
            )
            set_applied(conn, config, value.vacancy_id, None, True, NOW)
            set_applied(conn, config, value.vacancy_id, None, True, NOW)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM application_assertions").fetchone()[0], 1
            )
            set_applied(conn, config, value.vacancy_id, None, False, NOW)
            self.assertFalse(conn.execute("SELECT applied FROM manual_applications").fetchone()[0])
            wrong = config.model_copy(update={"owner_user_id": 999})
            with self.assertRaises(ValueError):
                set_applied(conn, wrong, value.vacancy_id, None, True, NOW)

    def test_feedback_note_uses_its_own_prompt_and_can_be_withdrawn(self):
        from job_watcher.telegram_bot.control import persist_bot_update
        from job_watcher.telegram_bot.api import BotUpdate
        from job_watcher.telegram_bot.preparation_repository import session_row
        from job_watcher.telegram_bot.feedback import (
            handle_feedback_action,
            export_feedback,
            record_match_feedback,
        )
        from job_watcher.telegram_bot.preparation_repository import queue_text
        from job_watcher.telegram_bot.preparation_actions import handle_prompt_reply

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            _, _, token = self.setup_selection(conn, config)
            callback = helpers.PreparationTests.callback(self, token)
            persist_bot_update(conn, callback, config, NOW)
            session = session_row(
                conn,
                conn.execute("SELECT session_id FROM preparation_sessions").fetchone()[0],
                config,
            )
            profile = session["evaluation"]["profile_results"][0]
            # A legacy prompt already pending at deployment keeps its original contract.
            ident = record_match_feedback(
                conn, config, session["evaluation"], profile, "evidence", "", NOW
            )
            part = queue_text(
                conn, config, session["session_id"], "Legacy note prompt", NOW, role="feedback"
            )
            conn.execute(
                "INSERT INTO preparation_prompts(part_id,session_id,kind,feedback_id) VALUES(%s,%s,'feedback',%s)",
                (part, session["session_id"], ident),
            )
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=555 WHERE preparation_role='feedback'"
            )
            reply = BotUpdate(
                update_id=10,
                sender_id=123456,
                chat_id=123456,
                chat_type="private",
                text="The seniority evidence is not in the vacancy.",
                reply_to_message_id=555,
            )
            self.assertTrue(handle_prompt_reply(conn, reply, config, NOW))
            self.assertEqual(export_feedback(conn, config.owner_id)[0]["note"], reply.text)
            handle_feedback_action(
                conn, "feedback_undo", {"feedback_id": ident}, session, config, NOW
            )
            self.assertTrue(export_feedback(conn, config.owner_id)[0]["withdrawn"])
