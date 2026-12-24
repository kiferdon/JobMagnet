import unittest
from uuid import uuid4

from job_watcher.matcher.processor import build_evaluation
from job_watcher.telegram_bot.rendering import render_notification
from tests.helpers import make_profile, make_publication


class LocalDeliveryTests(unittest.TestCase):
    def test_profile_overlap_creates_one_local_message(self):
        result = build_evaluation(
            uuid4(),
            1,
            [make_publication()],
            [
                make_profile(),
                make_profile(id="systems", name="Systems C++"),
            ],
        )
        body = render_notification(result)
        self.assertIn("Remote C++", body)
        self.assertIn("Systems C++", body)
        self.assertIn("https://careers.example.test/jobs/42", body)
        self.assertIn("Example", body)
        self.assertIn("skills", body)

    def test_unknown_conditions_are_explicit(self):
        result = build_evaluation(uuid4(), 1, [make_publication(facts={})], [make_profile()])
        body = render_notification(result)
        self.assertIn("Unknown", body)
