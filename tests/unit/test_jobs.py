import unittest
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from job_watcher.config import RetrySettings
from job_watcher.infrastructure.jobs import LeaseLost, assert_lease, failure_outcome


class JobsTests(unittest.TestCase):
    def test_retry_uses_five_attempts_and_declared_delays(self):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        retry = RetrySettings()
        outcomes = [failure_outcome(attempt, now, retry) for attempt in range(1, 6)]
        self.assertEqual([result[0] for result in outcomes], ["pending"] * 4 + ["failed"])
        self.assertEqual(
            [int((result[1] - now).total_seconds()) for result in outcomes[:4]],
            [1, 5, 30, 120],
        )
        self.assertIsNone(outcomes[-1][1])

    def test_expired_owner_cannot_commit(self):
        token = uuid4()
        now = datetime(2026, 1, 1, tzinfo=UTC)
        for current, expires in [(token, now), (uuid4(), now + timedelta(seconds=10))]:
            with self.subTest(current=current), self.assertRaises(LeaseLost):
                assert_lease(current, expires, token, now)
        assert_lease(token, now + timedelta(seconds=1), token, now)
