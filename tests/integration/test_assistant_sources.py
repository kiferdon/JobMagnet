from datetime import UTC, datetime
from tests.integration.support import ServiceCase
from tests.integration import test_assistant_intake as helpers
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.assistant_repository import claim_assistant_task, save_assistant_plan
from job_watcher.contracts.assistant import AssistantPlan, SourceAction


class SourceReviewTests(ServiceCase):
    def test_review_requires_owner_callback_and_does_not_activate_source(self):
        from job_watcher.telegram_bot.assistant_sources import (
            source_review_prerequisite,
            source_review_proof,
        )

        config = helpers.AssistantIntakeTests.config(self)
        now = datetime.now(UTC)
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, helpers.AssistantIntakeTests.update(self), config, now)
            persist_bot_update(
                conn,
                helpers.AssistantIntakeTests.update(self, 2, "/do monitor @testjobs"),
                config,
                now,
            )
            claim = claim_assistant_task(conn, config, now)
            action = SourceAction(kind="propose_source", key="source", address="@testjobs")
            save_assistant_plan(
                conn, claim, AssistantPlan(actions=[action]).model_dump(mode="json"), {}, now
            )
            result = source_review_prerequisite(
                conn,
                config,
                {"claim": claim.model_dump(mode="json"), "action": action.model_dump(mode="json")},
                now,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM assistant_proposals").fetchone()[0], 0
            )
            button = result["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            callback = helpers.AssistantIntakeTests.update(self, 3, "").model_copy(
                update={"callback_data": button}
            )
            persist_bot_update(conn, callback, config, now)
            # Release the original task; confirmation is a separate durable preinterpreted task.
            conn.execute(
                "UPDATE assistant_tasks SET state='needs_clarification',lease_token=NULL,lease_until=NULL WHERE task_id=%s",
                (claim.task_id,),
            )
            next_claim = claim_assistant_task(conn, config, now)
            confirmation = next_claim.plan.actions[0]
            self.assertIsNotNone(confirmation.review_confirmation_id)
            self.assertTrue(
                source_review_proof(
                    conn,
                    config,
                    {
                        "claim": next_claim.model_dump(mode="json"),
                        "action": confirmation.model_dump(mode="json"),
                    },
                    now,
                )["confirmed"]
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM assistant_proposals").fetchone()[0], 0
            )
