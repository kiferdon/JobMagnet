"""Automatic bounded re-requests of source retrievals ended by transient failures."""

from datetime import timedelta

from tests.integration import test_retrieval_replay as replay
from tests.integration.support import ServiceCase

URL = replay.URL
FULL = replay.FULL


class RetrievalRecoveryTests(ServiceCase):
    POST = replay.RetrievalReplayTests.POST

    def setUp(self):
        from job_watcher.matcher.live_processor import LiveMatcherProcessor
        from tests.live_helpers import make_live_settings

        super().setUp()
        self.config = make_live_settings(
            self, "matcher", content={"enabled": True}, codex={"enabled": True}
        ).config
        self.version = self.config.content.extraction_fingerprint
        self.processor = LiveMatcherProcessor(
            self.config.profiles,
            codex=self.config.codex,
            admission=self.config.admission,
            content=self.config.content,
        )

    post = replay.RetrievalReplayTests.post
    fail_retrieval = replay.RetrievalReplayTests.fail_retrieval
    deliver = replay.RetrievalReplayTests.deliver
    requested_events = replay.RetrievalReplayTests.requested_events

    def failed_at(self, conn, target):
        return conn.execute(
            "SELECT updated_at FROM description_requests WHERE target_url=%s", (target,)
        ).fetchone()[0]

    def recover(self, conn, now, **kwargs):
        from job_watcher.matcher.retrieval_recovery import recover_retrievals

        return recover_retrievals(conn, now, current_extraction_version=self.version, **kwargs)

    def test_transient_failure_is_re_requested_silently_after_each_delay_then_stops(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            self.fail_retrieval(conn, URL, "tls_error")
            failed = self.failed_at(conn, URL)
            events = self.requested_events(conn)
            # Not yet due: the first delay is one hour.
            early = self.recover(conn, failed + timedelta(minutes=59))
            self.assertEqual((early["due"], early["applied"]), ([], []))
            dry = self.recover(conn, failed + timedelta(hours=1), dry_run=True)
            self.assertEqual(len(dry["due"]), 1)
            self.assertEqual(self.requested_events(conn), events)
            for attempt, delay in enumerate((1, 6, 24), start=1):
                due = self.failed_at(conn, URL) + timedelta(hours=delay)
                self.assertEqual(self.recover(conn, due - timedelta(minutes=1))["applied"], [])
                result = self.recover(conn, due)
                self.assertEqual(len(result["applied"]), 1, attempt)
                state, payload = conn.execute(
                    "SELECT state,payload FROM description_requests WHERE target_url=%s", (URL,)
                ).fetchone()
                self.assertEqual(state, "pending")
                self.assertFalse(payload["notify"])
                self.assertEqual(self.requested_events(conn), events + attempt)
                self.assertEqual(
                    conn.execute("SELECT attempts FROM retrieval_recovery").fetchone()[0], attempt
                )
                self.fail_retrieval(conn, URL, "timeout")
            # Three recovery attempts are the bound.
            late = self.failed_at(conn, URL) + timedelta(days=7)
            self.assertEqual(self.recover(conn, late)["due"], [])

    def test_permanent_and_access_failures_and_old_requests_are_not_recovered(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            self.fail_retrieval(conn, URL, "access_denied", http_status=403)
            other = "https://careers.example.test/jobs/43"
            self.post(conn, text=FULL, external_id="102", application_url=other)
            self.fail_retrieval(conn, other, "missing_description")
            third = "https://careers.example.test/jobs/44"
            self.post(conn, text=FULL, external_id="103", application_url=third)
            self.fail_retrieval(conn, third, "connection_error")
            conn.execute(
                "UPDATE description_requests SET created_at=created_at-interval '31 days' WHERE target_url=%s",
                (third,),
            )
            later = self.failed_at(conn, third) + timedelta(days=2)
            self.assertEqual(self.recover(conn, later)["due"], [])

    def test_retrieval_still_retrying_in_the_web_reader_is_not_recovered(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            self.fail_retrieval(conn, URL, "timeout", retry_after=replay.LATER)
            later = self.failed_at(conn, URL) + timedelta(days=2)
            self.assertEqual(self.recover(conn, later)["due"], [])


class ContentAvailabilityTests(ServiceCase):
    """Waiting only while a request can still deliver; final failures are terminal."""

    POST = RetrievalRecoveryTests.POST

    def setUp(self):
        from job_watcher.matcher.live_processor import LiveMatcherProcessor
        from tests.live_helpers import make_live_settings

        super().setUp()
        self.config = make_live_settings(
            self, "matcher", content={"enabled": True}, codex={"enabled": True}
        ).config
        self.version = self.config.content.extraction_fingerprint
        self.processor = LiveMatcherProcessor(
            self.config.profiles,
            codex=self.config.codex,
            admission=self.config.admission,
            content=self.config.content,
        )

    post = RetrievalRecoveryTests.post
    fail_retrieval = RetrievalRecoveryTests.fail_retrieval
    deliver = RetrievalRecoveryTests.deliver
    requested_events = RetrievalRecoveryTests.requested_events
    failed_at = RetrievalRecoveryTests.failed_at
    recover = RetrievalRecoveryTests.recover

    def jobs(self, conn):
        return [
            r[0]
            for r in conn.execute(
                "SELECT state FROM codex_jobs WHERE state<>'superseded' ORDER BY created_at"
            )
        ]

    def card(self, conn):
        from job_watcher.matcher.feed import list_feed

        return list_feed(conn)["items"][0]

    def test_final_failure_without_post_text_is_content_unavailable(self):
        with self.role_connection("matcher") as conn:
            self.post(conn)  # too short for a post fallback
            self.assertEqual(self.jobs(conn), ["waiting_content"])
            self.assertEqual(self.card(conn)["state"], "waiting_content")
            self.fail_retrieval(conn, URL, "access_denied", http_status=403)
            self.assertEqual(self.jobs(conn), ["content_unavailable"])
            card = self.card(conn)
            self.assertEqual(card["state"], "content_unavailable")
            self.assertEqual(card["retrieval"]["label"], "Website denied access")
            from job_watcher.matcher.feed import list_feed

            self.assertEqual(list_feed(conn, category="content_unavailable")["total"], 1)
            self.assertEqual(list_feed(conn, category="waiting_content")["total"], 0)

    def test_transient_failure_waits_for_its_recovery_attempt(self):
        with self.role_connection("matcher") as conn:
            self.post(conn)
            self.fail_retrieval(conn, URL, "timeout")
            self.assertEqual(self.jobs(conn), ["waiting_content"])

    def test_stale_retry_is_finalized_once_without_a_re_request(self):
        from job_watcher.matcher.retrieval_recovery import finalize_stale_retries

        with self.role_connection("matcher") as conn:
            self.post(conn)
            self.fail_retrieval(conn, URL, "timeout", retry_after=replay.LATER)
            self.assertEqual(self.jobs(conn), ["waiting_content"])
            events = self.requested_events(conn)
            early = replay.LATER + timedelta(minutes=30)
            self.assertEqual(finalize_stale_retries(conn, self.processor, early), [])
            late = replay.LATER + timedelta(hours=2)
            self.assertEqual(len(finalize_stale_retries(conn, self.processor, late)), 1)
            state, result = conn.execute(
                "SELECT state,result FROM description_requests WHERE target_url=%s", (URL,)
            ).fetchone()
            self.assertEqual((state, result["retry_after"]), ("failed", None))
            self.assertEqual(self.jobs(conn), ["content_unavailable"])
            self.assertEqual(finalize_stale_retries(conn, self.processor, late), [])
            self.assertEqual(self.recover(conn, late + timedelta(days=2))["due"], [])
            self.assertEqual(self.requested_events(conn), events)

    def test_stale_host_cooldown_preserves_bounded_recovery(self):
        from job_watcher.matcher.retrieval_recovery import finalize_stale_retries

        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            self.fail_retrieval(conn, URL, "original_host_cooldown", retry_after=replay.LATER)
            events = self.requested_events(conn)
            self.assertEqual(self.recover(conn, replay.LATER - timedelta(minutes=1))["due"], [])
            after_stale = replay.LATER + timedelta(hours=2)
            self.assertEqual(len(finalize_stale_retries(conn, self.processor, after_stale)), 1)
            self.assertEqual(self.recover(conn, after_stale)["due"], [])
            retry = self.recover(conn, after_stale + timedelta(hours=1))
            self.assertEqual(len(retry["applied"]), 1)
            self.assertEqual(self.requested_events(conn), events + 1)
            state, payload = conn.execute(
                "SELECT state,payload FROM description_requests WHERE target_url=%s", (URL,)
            ).fetchone()
            self.assertEqual(state, "pending")
            self.assertFalse(payload["notify"])

    def test_post_fallback_is_not_assessed_while_its_page_is_re_requested(self):
        from job_watcher.matcher.semantic_repository import _NOT_AWAITING_PAGE

        def claimable(conn, now):
            return conn.execute(
                "SELECT count(*) FROM codex_jobs WHERE state='pending' AND next_attempt_at<=%s AND "
                + _NOT_AWAITING_PAGE,
                (now, now),
            ).fetchone()[0]

        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            self.fail_retrieval(conn, URL, "timeout")
            failed = self.failed_at(conn, URL)
            self.assertEqual(claimable(conn, failed), 1)
            self.assertEqual(len(self.recover(conn, failed + timedelta(hours=1))["applied"]), 1)
            self.assertEqual(claimable(conn, failed + timedelta(hours=1)), 0)
            self.fail_retrieval(conn, URL, "timeout")
            self.assertEqual(claimable(conn, failed + timedelta(hours=2)), 1)
