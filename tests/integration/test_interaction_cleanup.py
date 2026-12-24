"""Real PostgreSQL cleanup intent, fencing and retention boundaries."""

from datetime import timedelta
from tests.integration.support import ServiceCase
from tests.integration import test_preparation as helpers
from tests.integration.test_digests import NOW
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
from job_watcher.telegram_bot.preparation_repository import queue_text, session_row


class InteractionCleanupTests(ServiceCase):
    prepare = helpers.PreparationTests.prepare
    accept = helpers.PreparationTests.accept
    setup_selection = helpers.PreparationTests.setup_selection
    callback = helpers.PreparationTests.callback

    def seed_session(self, conn, config):
        _, _, token = self.setup_selection(conn, config)
        persist_bot_update(conn, self.callback(token), config, NOW)
        row = conn.execute("SELECT session_id FROM preparation_sessions").fetchone()
        conn.execute("UPDATE outbound_parts SET state='sent',telegram_message_id=100")
        conn.execute("UPDATE preparation_sessions SET anchor_message_id=9000")
        return session_row(conn, row[0], config)

    def test_cleanup_is_idempotent_scoped_and_targets_the_prompt_not_anchor(self):
        from job_watcher.telegram_bot.interaction_cleanup import retire_part

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            session = self.seed_session(conn, config)
            part = queue_text(
                conn, config, session["session_id"], "Feedback?", NOW, role="feedback"
            )
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=101 WHERE part_id=%s",
                (part,),
            )
            retire_part(conn, part, config, NOW)
            retire_part(conn, part, config, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE operation='delete'"
                ).fetchone()[0],
                1,
            )
            claim = claim_part(conn, NOW, config, allow_alerts=False, allow_digests=False)
            self.assertEqual((claim.operation, claim.target_message_id), ("delete", 101))
            complete_part(conn, claim, 101, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT cleanup_outcome FROM outbound_parts WHERE part_id=%s", (part,)
                ).fetchone()[0],
                "deleted",
            )
            protected = queue_text(conn, config, session["session_id"], "PDF", NOW, role="result")
            with self.assertRaises(ValueError):
                retire_part(conn, protected, config, NOW)
            wrong = config.model_copy(update={"owner_user_id": 999})
            with self.assertRaises(ValueError):
                retire_part(conn, part, wrong, NOW)

    def test_unsent_prompt_is_cancelled_and_sending_prompt_waits_for_confirmation(self):
        from job_watcher.telegram_bot.interaction_cleanup import retire_part

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            session = self.seed_session(conn, config)
            pending = queue_text(
                conn, config, session["session_id"], "Unused menu", NOW, role="settings"
            )
            retire_part(conn, pending, config, NOW)
            self.assertEqual(
                conn.execute(
                    "SELECT state,cleanup_outcome FROM outbound_parts WHERE part_id=%s", (pending,)
                ).fetchone(),
                ("superseded", "cancelled_unsent"),
            )
            prompt = queue_text(conn, config, session["session_id"], "Reply", NOW, role="feedback")
            sending = claim_part(conn, NOW, config)
            self.assertEqual(sending.part_id, prompt)
            retire_part(conn, prompt, config, NOW)
            self.assertIsNone(claim_part(conn, NOW, config))
            complete_part(conn, sending, 111, NOW)
            deletion = claim_part(conn, NOW, config)
            self.assertEqual(deletion.target_message_id, 111)

    def test_delete_retry_and_lost_lease_reuse_saved_target(self):
        from job_watcher.telegram_bot.interaction_cleanup import retire_part
        from job_watcher.telegram_bot.delivery import (
            mark_part_outcome,
            SendOutcome,
            recover_sending_parts,
        )

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            session = self.seed_session(conn, config)
            part = queue_text(conn, config, session["session_id"], "Reply", NOW, role="revision")
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=121 WHERE part_id=%s",
                (part,),
            )
            retire_part(conn, part, config, NOW)
            first = claim_part(conn, NOW, config)
            mark_part_outcome(
                conn,
                first,
                SendOutcome(kind="uncertain", error_code="transport_failure"),
                NOW,
                config,
            )
            second = claim_part(conn, NOW + timedelta(minutes=1), config)
            self.assertEqual(second.target_message_id, 121)
            recover_sending_parts(conn, NOW + timedelta(minutes=3), config)
            retry = claim_part(conn, NOW + timedelta(minutes=4), config)
            self.assertEqual(retry.target_message_id, 121)
