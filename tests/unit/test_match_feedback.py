import unittest


class FeedbackReasonTests(unittest.TestCase):
    def test_reason_labels_are_clear_and_bounded(self):
        from job_watcher.telegram_bot.feedback import REASONS

        self.assertEqual(
            set(REASONS), {"specialization", "location", "seniority", "evidence", "other"}
        )
        self.assertIn("evidence", REASONS["evidence"].lower())
        self.assertTrue(all(len(label) <= 60 for label in REASONS.values()))
