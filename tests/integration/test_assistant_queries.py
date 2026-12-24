"""Real service-owned queries return saved data without advancing delivery."""

from datetime import UTC, datetime

from tests.integration.support import ServiceCase
from tests.integration import test_monitor_feed as feed_helpers
from tests.live_helpers import make_live_settings


class AssistantQueryTests(ServiceCase):
    event = feed_helpers.MonitorFeedTests.event
    processor = feed_helpers.MonitorFeedTests.processor

    def test_worker_restart_reuses_plan_and_action_checkpoint(self):
        from pathlib import Path
        import tempfile
        from datetime import timedelta
        from tests.integration.test_assistant_intake import AssistantIntakeTests
        from job_watcher.telegram_bot.control import persist_bot_update
        from job_watcher.telegram_bot.assistant_commands import handle_assistant_command
        from job_watcher.assistant.project_query import service_query
        from job_watcher.contracts.assistant import AssistantPlan
        from job_watcher.dashboard.assistant_worker import run_assistant_once

        config = AssistantIntakeTests.config(self)
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, AssistantIntakeTests.update(self), config, datetime.now(UTC))
            persist_bot_update(
                conn,
                AssistantIntakeTests.update(self, 2, "Which model is answering me?"),
                config,
                datetime.now(UTC),
            )
        settings = make_live_settings(self, "telegram_bot", assistant={"enabled": True})
        clock = [datetime.now(UTC)]
        calls = []
        fail = [True]
        case = self

        class Bridge:
            def command(inner, name, payload=None):
                if name == "assistant-complete" and fail[0]:
                    fail[0] = False
                    raise OSError("synthetic connection loss")
                with case.role_connection("telegram_bot") as conn:
                    return handle_assistant_command(conn, config, name, payload, clock[0])

            def invoke(inner, service, operation, payload=None):
                if service != "telegram_bot":
                    return {"unavailable": True}
                with case.role_connection("telegram_bot") as conn:
                    return service_query(
                        conn,
                        settings,
                        {"operation": operation, "arguments": payload or {}},
                        clock[0],
                    )

        class Client:
            def interpret(inner, claim, context):
                calls.append(claim.task_id)
                return AssistantPlan.model_validate_json(
                    '{"actions":[{"kind":"runtime_status","key":"a","topic":"models"}],"question":null}'
                ), {"input_tokens": 20, "output_tokens": 10}

        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(
                run_assistant_once(
                    Path(directory), bridge=Bridge(), client_factory=lambda _: Client()
                )
            )
            clock[0] += timedelta(seconds=31)
            self.assertTrue(
                run_assistant_once(
                    Path(directory), bridge=Bridge(), client_factory=lambda _: Client()
                )
            )
        self.assertEqual(len(calls), 1)
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT state FROM assistant_tasks").fetchone()[0], "applied"
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM assistant_actions").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbound_parts WHERE assistant_role='result:0'"
                ).fetchone()[0],
                1,
            )

    def test_last_five_hft_matches_return_three_unique_records_and_preserve_state(self):
        from job_watcher.assistant.project_query import service_query

        settings = make_live_settings(self, "matcher", scored_monitoring=True)
        with self.role_connection("matcher") as conn:
            processor = self.processor()
            for number in range(1, 4):
                processor.handle(
                    conn,
                    self.event(
                        external_id=str(number),
                        application_url=f"https://careers.example.test/jobs/{number}",
                        text=f"Role: HFT C++ engineer {number}\nSkills: C++",
                    ),
                )
            processor.handle(
                conn,
                self.event(
                    external_id="duplicate",
                    application_url="https://careers.example.test/jobs/1",
                    text="Role: HFT C++ engineer 1\nSkills: C++",
                ),
            )
            processor.handle(
                conn,
                self.event(
                    external_id="python",
                    application_url="https://careers.example.test/jobs/4",
                    text="Role: HFT Python engineer\nSkills: Python",
                ),
            )
            before = conn.execute("SELECT count(*) FROM outbox").fetchone()[0]
            result = service_query(
                conn,
                settings,
                {
                    "operation": "query_matches",
                    "arguments": {"kind": "query_matches", "key": "a", "query": "HFT", "limit": 5},
                },
                datetime.now(UTC),
            )
            self.assertEqual(len(result["items"]), 3, result)
            self.assertEqual(len({item["id"] for item in result["items"]}), 3)
            self.assertEqual(
                {item["url"] for item in result["items"]},
                {f"https://careers.example.test/jobs/{n}" for n in range(1, 4)},
            )
            self.assertEqual(result["filter"], "Text filter: HFT")
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], before)

    def test_configuration_versions_use_owned_history_and_schedule_state(self):
        from job_watcher.assistant.project_query import service_query
        from job_watcher.matcher.repository import register_profiles

        settings = make_live_settings(self, "matcher")
        with self.role_connection("matcher") as conn:
            old = settings.config.profiles[0].model_copy(update={"version": 7, "policy_version": 5})
            register_profiles(conn, [old])
            value = service_query(
                conn,
                settings,
                {"operation": "configuration_versions", "arguments": {"profile_ids": [old.id]}},
                datetime.now(UTC),
            )
            self.assertEqual(value, {"profiles": {old.id: 7}, "policy_version": 5})
        settings = make_live_settings(self, "telegram_bot")
        with self.role_connection("telegram_bot") as conn:
            conn.execute(
                "INSERT INTO digest_schedule_state VALUES(true,9,%s,%s)",
                ("synthetic-fingerprint", datetime.now(UTC)),
            )
            value = service_query(
                conn, settings, {"operation": "configuration_versions"}, datetime.now(UTC)
            )
            self.assertEqual(value, {"digest_version": 9})
