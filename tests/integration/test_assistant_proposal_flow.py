"""Owner-bound proposal buttons use exact immutable manifests."""

from datetime import UTC, datetime
from pathlib import Path
import tempfile

from tests.integration.support import ServiceCase
from tests.integration import test_assistant_intake as intake_helpers
from tests.unit import test_assistant_proposals as proposal_helpers
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.assistant_repository import claim_assistant_task, save_assistant_plan
from job_watcher.contracts.assistant import AssistantPlan, SettingAction


class ProposalFlowTests(ServiceCase):
    def test_show_changes_is_read_only_and_duplicate_deploy_is_one_operation(self):
        from job_watcher.assistant.proposals import prepare_project_change
        from job_watcher.telegram_bot.assistant_proposals import register_proposal

        config = intake_helpers.AssistantIntakeTests.config(self)
        now = datetime.now(UTC)
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, intake_helpers.AssistantIntakeTests.update(self), config, now)
            persist_bot_update(
                conn,
                intake_helpers.AssistantIntakeTests.update(self, 2, "/do change time"),
                config,
                now,
            )
            claim = claim_assistant_task(conn, config, now)
            action = SettingAction(
                kind="propose_setting", key="time", setting="digest_schedule.time", value="10:30"
            )
            save_assistant_plan(
                conn, claim, AssistantPlan(actions=[action]).model_dump(mode="json"), {}, now
            )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proposal_helpers.ProposalTests.setup_root(self, root)
            manifest, diff = prepare_project_change(
                root, claim, action, proposal_helpers.FakeBridge()
            )
            before = {p: p.read_bytes() for p in (root / "config").rglob("*") if p.is_file()}
            with self.role_connection("telegram_bot") as conn:
                outcome = register_proposal(
                    conn,
                    config,
                    {
                        "claim": claim.model_dump(mode="json"),
                        "key": action.key,
                        "manifest": manifest.model_dump(mode="json"),
                        "diff": diff,
                    },
                    now,
                )
                tokens = [
                    item["callback_data"]
                    for row in outcome["reply_markup"]["inline_keyboard"]
                    for item in row
                ]
                buttons = [
                    item["text"]
                    for row in outcome["reply_markup"]["inline_keyboard"]
                    for item in row
                ]
                self.assertEqual(buttons, ["Show changes", "Deploy"])
                for ident, token in enumerate([tokens[0], tokens[1], tokens[1]], 3):
                    update = intake_helpers.AssistantIntakeTests.update(self, ident, "")
                    update = update.model_copy(update={"callback_data": token})
                    persist_bot_update(conn, update, config, now)
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM assistant_operations").fetchone()[0], 1
                )
                self.assertEqual(
                    conn.execute("SELECT state FROM assistant_operations").fetchone()[0], "queued"
                )
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM assistant_proposals").fetchone()[0], 1
                )
                from job_watcher.telegram_bot.assistant_proposals import (
                    claim_project_deploy,
                    complete_project_deploy,
                )

                operation = claim_project_deploy(conn, config, now)
                result = {"state": "applied", "text": "Exact synthetic configuration applied."}
                message = {"operation": operation, "result": result}
                self.assertTrue(complete_project_deploy(conn, config, message, now)["accepted"])
                self.assertTrue(complete_project_deploy(conn, config, message, now)["accepted"])
                self.assertEqual(
                    conn.execute(
                        "SELECT count(*) FROM outbound_parts WHERE assistant_role LIKE 'deploy-result-%'"
                    ).fetchone()[0],
                    1,
                )

            with self.role_connection("telegram_bot") as conn:
                conn.execute("UPDATE assistant_proposals SET state='stale'")
                callback = intake_helpers.AssistantIntakeTests.update(self, 6, "").model_copy(
                    update={"callback_data": tokens[1]}
                )
                persist_bot_update(conn, callback, config, now)
                persist_bot_update(
                    conn,
                    intake_helpers.AssistantIntakeTests.update(self, 7, "/status"),
                    config,
                    now,
                )
                self.assertEqual(
                    conn.execute("SELECT next_update_id FROM bot_poll_state").fetchone()[0], 8
                )
            self.assertTrue(all(p.read_bytes() == value for p, value in before.items()))
