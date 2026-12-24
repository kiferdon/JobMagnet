"""A failed revision retains working recovery actions and the previous CV."""

from tests.integration import test_document_delivery as helpers
from tests.integration.support import ServiceCase
from tests.integration.test_digests import NOW
from job_watcher.contracts.applications import DraftFailed
from job_watcher.telegram_bot.api import BotUpdate
from job_watcher.telegram_bot.preparation_actions import handle_session_action, handle_prompt_reply
from job_watcher.telegram_bot.preparation_repository import request_draft, session_row


class RevisionRecoveryTests(ServiceCase):
    prepare = helpers.DocumentDeliveryTests.prepare
    accept = helpers.DocumentDeliveryTests.accept
    setup_selection = helpers.DocumentDeliveryTests.setup_selection
    callback = helpers.DocumentDeliveryTests.callback
    seed_job = helpers.DocumentDeliveryTests.seed_job
    ingest = helpers.DocumentDeliveryTests.ingest
    completed = helpers.DocumentDeliveryTests.completed

    def fail_revision(self, conn, config, request, code="resume_page_limit"):
        self.ingest(
            conn,
            config,
            DraftFailed(
                **request.model_dump(include={"owner_id", "session_id", "job_id", "revision"}),
                state_version=10,
                error_code=code,
            ),
        )

    def actions(self, conn, session_id):
        body, markup = conn.execute(
            "SELECT body,reply_markup FROM outbound_parts WHERE session_id=%s "
            "AND state='pending' AND operation='edit'",
            (session_id,),
        ).fetchone()
        tokens = [
            b["callback_data"][2:]
            for row in markup["inline_keyboard"]
            for b in row
            if "callback_data" in b
        ]
        actions = conn.execute(
            "SELECT action,target FROM action_tokens WHERE token=ANY(%s)",
            (tokens,),
        ).fetchall()
        return body, dict(actions)

    def test_failed_page_limit_can_be_explained_and_corrected_by_reply(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.fail_revision(conn, config, request)
            body, actions = self.actions(conn, request.session_id)
            self.assertIn("page limit", body.lower())
            self.assertIn("saved", body.lower())
            self.assertIn("revision", actions)
            self.assertNotIn("answer_questions", actions)
            session = session_row(conn, request.session_id, config)
            self.assertTrue(
                handle_session_action(
                    conn,
                    "revision",
                    {"job_id": str(request.job_id)},
                    session,
                    config,
                    NOW,
                )
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0], 1)
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=901 "
                "WHERE preparation_role='revision'"
            )
            update = BotUpdate(
                update_id=880,
                sender_id=config.owner_user_id,
                chat_id=config.destination_chat_id,
                chat_type="private",
                reply_to_message_id=901,
                text="Prioritize the recent role and shorten older roles to one page.",
            )
            self.assertTrue(handle_prompt_reply(conn, update, config, NOW))
            self.assertFalse(handle_prompt_reply(conn, update, config, NOW))
            latest = conn.execute(
                "SELECT request FROM preparation_jobs ORDER BY revision DESC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(latest["instructions"], update.text)
            self.assertEqual(latest["parent_job_id"], str(request.job_id))
            self.assertEqual(latest["revision"], 2)

    def test_failed_revision_can_retrieve_prior_pdf_and_edit_from_its_old_button(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            original = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(original))
            request = request_draft(
                conn,
                original.session_id,
                config,
                NOW,
                new_revision=True,
                instructions="Expand the recent role.",
            )
            self.fail_revision(conn, config, request)
            body, actions = self.actions(conn, request.session_id)
            self.assertIn("revision", actions)
            self.assertEqual(actions["retrieve"]["job_id"], str(original.job_id))
            session = session_row(conn, request.session_id, config)
            before = conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0]
            self.assertTrue(
                handle_session_action(conn, "retrieve", actions["retrieve"], session, config, NOW)
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0], before
            )
            self.assertTrue(
                handle_session_action(
                    conn,
                    "revision",
                    {"job_id": str(original.job_id)},
                    session,
                    config,
                    NOW,
                )
            )
            prompt = conn.execute(
                "SELECT job_id FROM preparation_prompts WHERE kind='revision'"
            ).fetchone()
            self.assertEqual(prompt[0], request.job_id)

    def test_stale_success_button_cannot_revise_an_active_job(self):
        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            original = self.seed_job(conn, config)
            self.ingest(conn, config, self.completed(original))
            request_draft(conn, original.session_id, config, NOW, new_revision=True)
            self.assertFalse(
                handle_session_action(
                    conn,
                    "revision",
                    {"job_id": str(original.job_id)},
                    session_row(conn, original.session_id, config),
                    config,
                    NOW,
                )
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM preparation_prompts").fetchone()[0], 0
            )
