"""Application destinations come from Hirify's documented reveal response."""

import unittest
from tests.unit import test_hirify_api as helpers


class ApplicationLinkTests(unittest.TestCase):
    client = helpers.HirifyApiTests.client

    def test_reveal_uses_only_documented_numeric_endpoint(self):
        opener = helpers.Opener(
            {"ok": True, "data": {"vacancy_id": 12, "url": "https://jobs.example.org/job/12"}}
        )
        client = self.client(opener)
        self.assertEqual(client.reveal_vacancy(12)["url"], "https://jobs.example.org/job/12")
        self.assertEqual(opener.requests[0].method, "POST")
        self.assertTrue(opener.requests[0].full_url.endswith("/vacancies/12/reveal"))
        with self.assertRaises(ValueError):
            client.reveal_vacancy(True)

    def test_only_unambiguous_public_contact_destination_is_accepted(self):
        from job_watcher.web_reader.application_links import reveal_destination

        self.assertEqual(
            reveal_destination({"source_url": "https://careers.example.org/12"}),
            "https://careers.example.org/12",
        )
        self.assertIsNone(reveal_destination({"source_url": "http://127.0.0.1/private"}))
        self.assertIsNone(reveal_destination({"source_url": "https://hirify.me/jobs/12"}))
        self.assertIsNone(
            reveal_destination(
                {"url": "https://one.example.org/1", "source_url": "https://two.example.org/2"}
            )
        )

    def test_revealed_contact_url_has_priority_over_company_linkedin_page(self):
        from job_watcher.web_reader.application_links import reveal_destination

        self.assertEqual(
            reveal_destination(
                {
                    "linkedin": "https://www.linkedin.com/company/example",
                    "contacts": [
                        {
                            "type": "url",
                            "value": "https://careers.example.org/job/12",
                            "short_code": "opaque",
                        }
                    ],
                }
            ),
            "https://careers.example.org/job/12",
        )

    def test_source_card_edit_keeps_html_formatting(self):
        from job_watcher.telegram_bot.delivery import perform_outbound
        from types import SimpleNamespace
        from unittest.mock import Mock

        claim = SimpleNamespace(
            operation="edit",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": []},
            target_message_id=71,
            destination=42,
            body="<b>Vacancy</b>",
        )
        client = Mock()
        perform_outbound(claim, client, None)
        self.assertEqual(client.edit_message.call_args.kwargs.get("parse_mode"), "HTML")
