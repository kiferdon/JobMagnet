import unittest

from tests.http_bot import HttpBotServer


class MonitorApiTests(unittest.TestCase):
    def test_scored_urgent_card_includes_fit_and_evidence(self):
        import json
        from job_watcher.contracts.scored import EvaluationV3
        from job_watcher.domain.scoring import evaluate_scored
        from job_watcher.telegram_bot.rendering import render_live_notification
        from job_watcher.config_live import LiveConfig
        from tests.live_helpers import live_config_data, make_live_evaluation

        config = LiveConfig.model_validate_json(json.dumps(live_config_data()))
        base = make_live_evaluation()
        data = base.model_dump(mode="json")
        data["profile_results"] = [
            evaluate_scored(base.facts, config.profiles[0]).model_dump(mode="json")
        ]
        body = render_live_notification(
            EvaluationV3.model_validate_json(json.dumps(data)), "Asia/Yekaterinburg"
        )
        self.assertIn("<b>1.00</b>", body)
        self.assertIn("Criteria resolved: <b>100%</b>", body)

    def test_edit_confirmation_rejects_boolean_message_id(self):
        from job_watcher.telegram_bot.api import BotApiError

        with HttpBotServer() as server:
            server.edit_result = {"message_id": True, "chat": {"id": 123456, "type": "private"}}
            with self.assertRaises(BotApiError):
                server.client().edit_message(1, 123456, "Updated")

    def test_large_unicode_overview_keeps_all_ten_entries_in_one_message(self):
        from job_watcher.telegram_bot.monitor import render_overview
        from job_watcher.config_live import LiveConfig
        from tests.live_helpers import live_config_data

        class Rows:
            def __init__(self, data):
                self.data = data

            def fetchone(self):
                return self.data[0]

            def fetchall(self):
                return self.data

        class Connection:
            def execute(self, sql, params=None):
                if "owner_search_settings" in sql:
                    return Rows([None])
                if "count(*)" in sql:
                    return Rows([(10,)])
                payload = dict(
                    facts=dict(role="😀" * 100, company="😀" * 100),
                    application_url="https://example.test/" + ("a" * 260),
                    profile_results=[
                        dict(
                            profile_id="synthetic-cpp",
                            profile_version=1,
                            score="1.00",
                            coverage="1.00",
                            category="strong",
                        )
                    ],
                )
                return Rows([(payload,)] * 10)

        config = LiveConfig.model_validate_json(__import__("json").dumps(live_config_data()))
        text = render_overview(Connection(), config, live=True)
        self.assertIn("23:00", text)
        self.assertIn("08:00", text)
        self.assertIn("/overview", text)
        self.assertIn("10. 1.00", text)
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4000)

    def test_private_edit_confirms_same_target_and_does_not_send_a_new_message(self):
        with HttpBotServer() as server:
            result = server.client().edit_message(42, 123456, "Updated synthetic overview")
            self.assertEqual(result.message_id, 42)
            self.assertEqual(len(server.messages), 0)
            self.assertEqual(server.edits[0]["message_id"], 42)

    def test_unchanged_edit_is_success_but_missing_anchor_is_local_failure(self):
        from job_watcher.telegram_bot.api import BotApiError

        with HttpBotServer() as server:
            server.edit_error = {
                "error_code": 400,
                "description": "Bad Request: message is not modified",
            }
            self.assertEqual(server.client().edit_message(42, 123456, "Same").message_id, 42)
            server.edit_error = {
                "error_code": 400,
                "description": "Bad Request: message to edit not found",
            }
            with self.assertRaises(BotApiError) as raised:
                server.client().edit_message(42, 123456, "Same")
            self.assertEqual(raised.exception.code, "message_uneditable")
