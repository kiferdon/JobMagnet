import unittest


class SourceRankingTests(unittest.TestCase):
    def test_wilson_bound_accounts_for_sample_size(self):
        from job_watcher.matcher.source_statistics import wilson_lower_bound

        self.assertIsNone(wilson_lower_bound(0, 0))
        self.assertEqual(wilson_lower_bound(0, 100), 0)
        self.assertGreater(wilson_lower_bound(80, 100), wilson_lower_bound(1, 1))
        self.assertLess(wilson_lower_bound(10, 20), 0.5)

    def test_invalid_ranking_queries_and_impossible_counts_are_rejected(self):
        from job_watcher.matcher.source_statistics import statistics_parameters, wilson_lower_bound

        for args in [dict(days=0), dict(days=True), dict(days=366), dict(minimum_sample=0)]:
            with self.assertRaises(ValueError):
                statistics_parameters(**args)
        with self.assertRaises(ValueError):
            wilson_lower_bound(2, 1)
