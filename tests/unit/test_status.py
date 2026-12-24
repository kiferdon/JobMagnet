import unittest

from scripts.check_local_pipeline import work_complete


class StatusTests(unittest.TestCase):
    def test_failed_pending_or_unpublished_work_prevents_acceptance(self):
        ready = {"pending_outbox": 0, "unfinished_jobs": 0, "failed_jobs": 0}
        self.assertTrue(work_complete([ready]))
        for field in ready:
            with self.subTest(field=field):
                self.assertFalse(work_complete([{**ready, field: 1}]))
