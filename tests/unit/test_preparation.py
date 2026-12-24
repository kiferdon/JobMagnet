"""Digest selectors stay attached to immutable entries and bounded HTML parts."""

import unittest
from tests.integration.test_digests import scored
from tests.live_helpers import live_config_data
from job_watcher.config_live import LiveConfig


class PreparationRenderingTests(unittest.TestCase):
    def test_entry_boundary_split_keeps_single_selector_on_long_entry(self):
        from job_watcher.telegram_bot.preparation import selector_parts

        config = LiveConfig.model_validate(
            live_config_data(delivery_limits={"max_utf16_units": 256})
        )
        first = scored("0.7").model_dump(mode="json")
        first["facts"]["company"] = "Large & <Company> " * 100
        second = scored("0.8").model_dump(mode="json")
        parts = selector_parts([first, second], config)
        selections = [entry for _, entries in parts for entry in entries]
        self.assertEqual(
            [entry["vacancy_id"] for entry in selections],
            [first["vacancy_id"], second["vacancy_id"]],
        )
        self.assertGreater(len(parts), 2)
        self.assertTrue(any("continued" in body for body, _ in parts))
        self.assertTrue(all(len(body.encode("utf-16-le")) // 2 <= 192 for body, _ in parts))

    def test_ambiguous_role_requires_explicit_template_selection(self):
        from job_watcher.telegram_bot.preparation import select_template

        catalog = [
            {"template_id": "cpp", "version": 4, "language": "en"},
            {"template_id": "gamedev", "version": 4, "language": "en"},
        ]
        self.assertIsNone(
            select_template(catalog, {"facts": {"title": "Software engineer"}}, "en")[0]
        )
        self.assertEqual(
            select_template(catalog, {"facts": {"title": "C++ gameplay engineer"}}, "en")[0][
                "template_id"
            ],
            "gamedev",
        )
        self.assertIsNone(select_template(catalog, {"facts": {"title": "C++ engineer"}}, "ru")[0])
        retired = [{"template_id": "cpp-en", "version": 4, "language": "en"}]
        self.assertEqual(
            select_template(retired, {"facts": {"title": "C++ engineer"}}, "en")[0], retired[0]
        )

    def test_template_button_picks_the_variant_in_the_session_language(self):
        from job_watcher.telegram_bot.preparation import template_variant

        catalog = [
            {"template_id": "gamedev", "version": 3, "language": "en"},
            {"template_id": "gamedev", "version": 3, "language": "ru"},
            {"template_id": "hft", "version": 2, "language": "en"},
        ]
        button = {"template_id": "gamedev"}
        self.assertEqual(template_variant(catalog, button, "ru"), catalog[1])
        self.assertEqual(template_variant(catalog, button, "en"), catalog[0])
        # A single variant switches the language.
        self.assertEqual(template_variant(catalog, {"template_id": "hft"}, "ru"), catalog[2])
        self.assertIsNone(template_variant(catalog, {"template_id": "cpp"}, "en"))
        # Buttons sent before the rule named one variant.
        old = {"template_id": "gamedev", "version": 3, "language": "en", "job_family": "gamedev"}
        self.assertEqual(template_variant(catalog, old, "ru"), catalog[0])
        self.assertIsNone(template_variant(catalog, {**old, "version": 2}, "en"))


class CallbackApiTests(unittest.TestCase):
    def test_callback_and_reply_metadata_survive_polling_and_acknowledgement(self):
        import json
        from io import BytesIO
        from job_watcher.telegram_bot.api import BotApiClient

        calls = []

        def transport(request, timeout):
            body = json.loads(request.data)
            calls.append(body)
            if "getUpdates" in request.full_url:
                value = [
                    {
                        "update_id": 5,
                        "callback_query": {
                            "id": "opaque-query",
                            "data": "a:token",
                            "from": {"id": 42},
                            "message": {"message_id": 9, "chat": {"id": 42, "type": "private"}},
                        },
                    },
                    {
                        "update_id": 6,
                        "message": {
                            "message_id": 10,
                            "from": {"id": 42},
                            "chat": {"id": 42, "type": "private"},
                            "text": "shorten it",
                            "reply_to_message": {"message_id": 8},
                        },
                    },
                ]
            else:
                value = True
            return BytesIO(json.dumps({"ok": True, "result": value}).encode())

        client = BotApiClient("synthetic", transport=transport)
        updates = client.get_updates(0)
        self.assertEqual(updates[0].callback_data, "a:token")
        self.assertIsNone(updates[0].text)
        self.assertEqual(updates[1].reply_to_message_id, 8)
        client.answer_callback(updates[0].callback_id)
        self.assertEqual(calls[0]["allowed_updates"], ["message", "callback_query"])
        self.assertEqual(calls[1]["callback_query_id"], "opaque-query")
