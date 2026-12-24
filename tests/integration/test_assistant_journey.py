"""Owner conversation survives turns and routes read-only/development requests truthfully."""

from datetime import UTC, datetime
from pathlib import Path
import tempfile

from tests.integration.support import ServiceCase
from tests.integration import test_assistant_intake as helpers
from tests.live_helpers import make_live_settings
from job_watcher.contracts.assistant import AssistantPlan, RuntimeAction, BriefAction
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.assistant_commands import handle_assistant_command
from job_watcher.assistant.project_query import service_query
from job_watcher.dashboard.assistant_worker import run_assistant_once


class AssistantJourneyTests(ServiceCase):
    def test_clarification_model_question_and_development_brief_preserve_state(self):
        config = helpers.AssistantIntakeTests.config(self)
        now = datetime.now(UTC)
        case = self
        seen = []
        plans = [
            AssistantPlan(actions=[], question="Which CV should I revise?"),
            AssistantPlan(
                actions=[RuntimeAction(kind="runtime_status", key="model", topic="models")]
            ),
            AssistantPlan(
                actions=[
                    BriefAction(
                        kind="record_task_brief",
                        key="brief",
                        title="New board adapter",
                        description="Investigate and implement an adapter in a coding session.",
                    )
                ]
            ),
        ]

        class Client:
            def interpret(inner, claim, context):
                seen.append(context)
                return plans[len(seen) - 1], {"input_tokens": 30, "output_tokens": 20}

        class Bridge:
            def command(inner, command, payload=None):
                with case.role_connection("telegram_bot") as conn:
                    return handle_assistant_command(conn, config, command, payload, now)

            def invoke(inner, service, operation, payload=None):
                settings = make_live_settings(case, service)
                if service == "telegram_bot":
                    settings = settings.model_copy(update={"config": config})
                with case.role_connection(service) as conn:
                    return service_query(
                        conn, settings, {"operation": operation, "arguments": payload or {}}, now
                    )

        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, helpers.AssistantIntakeTests.update(self), config, now)
        with tempfile.TemporaryDirectory() as name:
            for index, text in enumerate(
                [
                    "Revise that CV.",
                    "Which model is answering me?",
                    "/do Implement another source adapter.",
                ],
                2,
            ):
                with self.role_connection("telegram_bot") as conn:
                    persist_bot_update(
                        conn, helpers.AssistantIntakeTests.update(self, index, text), config, now
                    )
                self.assertTrue(
                    run_assistant_once(
                        Path(name), bridge=Bridge(), client_factory=lambda _: Client()
                    )
                )
        self.assertEqual(
            seen[1]["conversation"]["linked_parent"]["question"], "Which CV should I revise?"
        )
        with self.role_connection("telegram_bot") as conn:
            states = conn.execute(
                "SELECT state,result FROM assistant_tasks ORDER BY update_id"
            ).fetchall()
            self.assertEqual([r[0] for r in states], ["needs_clarification", "applied", "applied"])
            self.assertIn("gpt-6.1-sol", states[1][1]["text"])
            self.assertIn("no code was implemented", states[2][1]["text"])
            self.assertNotIn("reply_markup", states[2][1])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM assistant_preferences").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM assistant_proposals").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM assistant_operations").fetchone()[0], 0
            )
