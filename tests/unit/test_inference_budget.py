"""Optional daily caps constrain requests independently of provider access."""

import unittest


class InferenceBudgetTests(unittest.TestCase):
    def test_disabled_caps_and_independent_caps_account_for_next_reservation(self):
        from job_watcher.domain.inference_budget import daily_budget_available

        cases = [
            ((10000, 200000000, None, None, 5000), True),
            ((10, 200000000, 10, None, 5000), False),
            ((9, 200000000, 10, None, 5000), True),
            ((10000, 900, None, 1000, 100), True),
            ((10000, 900, None, 1000, 101), False),
            ((9, 900, 10, 1000, 100), True),
            ((10, 900, 10, 1000, 100), False),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(daily_budget_available(*args), expected)
