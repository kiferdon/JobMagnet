"""Cancellation preserves effects and stops uncommitted followup work."""

from datetime import UTC, datetime
from tests.integration.support import ServiceCase
from tests.integration import test_assistant_intake as helpers
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.assistant_repository import claim_assistant_task


class RecoveryTests(ServiceCase):
    def test_cancel_queued_request_makes_no_model_admission(self):
        config = helpers.AssistantIntakeTests.config(self)
        now = datetime.now(UTC)
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, helpers.AssistantIntakeTests.update(self), config, now)
            persist_bot_update(
                conn,
                helpers.AssistantIntakeTests.update(self, 2, "/do change my preferences"),
                config,
                now,
            )
            ident = conn.execute("SELECT task_id FROM assistant_tasks").fetchone()[0]
            persist_bot_update(
                conn,
                helpers.AssistantIntakeTests.update(self, 3, "/cancel " + str(ident)),
                config,
                now,
            )
            self.assertIsNone(claim_assistant_task(conn, config, now))
            self.assertEqual(
                conn.execute("SELECT state FROM assistant_tasks").fetchone()[0], "cancelled"
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM assistant_usage").fetchone()[0], 0)

    def test_service_drain_blocks_claims_without_consuming_attempts(self):
        from job_watcher.infrastructure.runtime_control import set_drain
        from uuid import uuid4

        config = helpers.AssistantIntakeTests.config(self)
        now = datetime.now(UTC)
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, helpers.AssistantIntakeTests.update(self), config, now)
            persist_bot_update(
                conn, helpers.AssistantIntakeTests.update(self, 2, "question"), config, now
            )
            operation = str(uuid4())
            set_drain(conn, {"operation_id": operation, "enabled": True}, now)
            self.assertIsNone(claim_assistant_task(conn, config, now))
            self.assertEqual(
                conn.execute("SELECT attempt_count FROM assistant_tasks").fetchone()[0], 0
            )
            set_drain(conn, {"operation_id": operation, "enabled": False}, now)
            self.assertIsNotNone(claim_assistant_task(conn, config, now))

    def test_deploy_drain_does_not_advance_digest_schedule_state(self):
        from job_watcher.config_delivery import DigestSchedule
        from job_watcher.infrastructure.runtime_control import set_drain
        from job_watcher.telegram_bot.digests import plan_due_digest
        from uuid import uuid4

        config = helpers.AssistantIntakeTests.config(self).model_copy(
            update={"notifications_enabled": True, "digest_schedule": DigestSchedule(enabled=True)}
        )
        now = datetime.now(UTC)
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, helpers.AssistantIntakeTests.update(self), config, now)
            set_drain(conn, {"operation_id": str(uuid4()), "enabled": True}, now)
            self.assertIsNone(plan_due_digest(conn, config, now))
            self.assertEqual(
                conn.execute("SELECT count(*) FROM digest_schedule_state").fetchone()[0], 0
            )
