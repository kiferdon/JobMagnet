import contextlib
from decimal import Decimal
import io
import json
from types import SimpleNamespace
import unittest

from job_watcher.contracts.semantic import JevSettings
from job_watcher.dashboard import jev_worker
from job_watcher.matcher import jev, jev_shadow
from tests.unit.test_jev import HARD_RULE, answers, profile

TEXT = "Synthetic vacancy text that must never reach the worker log."


def config(**jev_options):
    return SimpleNamespace(profiles=[profile()], jev=JevSettings(enabled=True, **jev_options))


def returned(rules=(HARD_RULE,), **picks):
    questions = jev.build_questions([profile()], list(rules))
    return dict(
        id="job-1",
        answers=answers(questions, **picks),
        usage={"input_tokens": 1200, "output_tokens": 0},
        model="jev-1.14.0",
    )


class EvaluateTests(unittest.TestCase):
    def test_valid_answers_give_both_decisions_and_scores(self):
        decision = jev_shadow.evaluate(config(), [HARD_RULE], returned())
        self.assertEqual((True, "score"), (decision["send"], decision["reason"]))
        self.assertEqual((True, "score"), (decision["send_lenient"], decision["reason_lenient"]))
        self.assertEqual(1200, decision["input_tokens"])
        self.assertEqual("0.75", decision["results"]["profile-synthetic"]["filter_score"])

    def test_location_only_rejection_differs_between_modes(self):
        item = returned(
            **{"work.remote_from_allowed": 0.0, "work.onsite_allowed": 0.0, "work.relocation": 0.0}
        )
        decision = jev_shadow.evaluate(config(), [HARD_RULE], item)
        self.assertEqual((False, "criteria"), (decision["send"], decision["reason"]))
        self.assertEqual(
            (True, "location_unsure"), (decision["send_lenient"], decision["reason_lenient"])
        )

    def test_cutoff_comes_from_settings(self):
        decision = jev_shadow.evaluate(config(cutoff=Decimal("0.80")), [HARD_RULE], returned())
        self.assertEqual((False, "low_score"), (decision["send"], decision["reason"]))

    def test_answers_for_other_questions_are_rejected(self):
        # Answers built for a different rule set do not match the matcher's questions.
        with self.assertRaises(jev.JevError) as caught:
            jev_shadow.evaluate(config(), [HARD_RULE], returned(rules=()))
        self.assertEqual("jev_invalid_response", caught.exception.code)
        with self.assertRaises(jev.JevError):
            jev_shadow.evaluate(config(), [HARD_RULE], "not an item")
        broken = returned()
        broken["usage"] = {"input_tokens": -1, "output_tokens": 0}
        with self.assertRaises(jev.JevError):
            jev_shadow.evaluate(config(), [HARD_RULE], broken)

    def test_error_codes_are_fixed_slugs(self):
        self.assertEqual("jev_unavailable", jev_shadow._error_code("jev_unavailable"))
        self.assertEqual("jev_failed", jev_shadow._error_code("Bearer secret\nvalue"))
        self.assertEqual("jev_failed", jev_shadow._error_code(None))


class FakeClient:
    def __init__(self, *, fail=None):
        self.calls, self.fail = [], fail

    def ask(self, state, questions):
        self.calls.append((state, questions))
        if self.fail:
            raise jev.JevError(self.fail)
        return (
            answers(questions),
            {"input_tokens": 100 * len(questions), "output_tokens": 0},
            "jev-1.14.0",
        )


class WorkerTests(unittest.TestCase):
    def batch(self):
        return dict(
            token="00000000-0000-4000-8000-000000000001",
            model="jev-1.14.0",
            timeout_seconds=60,
            profiles=[profile().model_dump(mode="json")],
            items=[dict(id="job-1", text=TEXT, feedback_rules=[HARD_RULE])],
        )

    def run_worker(self, client, batch=None):
        calls = []

        def command(root, name, payload=None):
            calls.append((name, payload))
            if name == "jev-claim":
                return batch
            return {"completed": 1, "failed": 0}

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            wait = jev_worker.run_once(
                "/nonexistent", command=command, client_factory=lambda *a, **k: client, key="k"
            )
        return wait, calls, output.getvalue()

    def test_no_work_waits(self):
        wait, calls, _ = self.run_worker(FakeClient(), batch=None)
        self.assertEqual(jev_worker.IDLE_SECONDS, wait)
        self.assertEqual(["jev-claim"], [name for name, _ in calls])

    def test_two_requests_are_merged_and_the_log_holds_no_text(self):
        client = FakeClient()
        wait, calls, log = self.run_worker(client, self.batch())
        self.assertEqual(0, wait)
        self.assertEqual(2, len(client.calls))
        job_state, readiness_state = client.calls[0][0], client.calls[1][0]
        self.assertNotIn("candidate_facts", job_state)
        self.assertIn("candidate_facts", readiness_state)
        name, payload = calls[-1]
        self.assertEqual("jev-complete", name)
        item = payload["items"][0]
        questions = jev.build_questions([profile()], [HARD_RULE])
        self.assertEqual(set(questions), set(item["answers"]))
        self.assertEqual(100 * len(questions), item["usage"]["input_tokens"])
        # The merged item passes the matcher's own validation.
        jev_shadow.evaluate(config(), [HARD_RULE], item)
        self.assertNotIn(TEXT, log)
        self.assertNotIn("Synthetic C++ systems work", log)
        self.assertNotIn("candidate_facts", json.dumps(payload))

    def test_item_failure_is_reported_per_item(self):
        _, calls, log = self.run_worker(FakeClient(fail="jev_unavailable"), self.batch())
        payload = calls[-1][1]
        self.assertEqual([{"id": "job-1", "error": "jev_unavailable"}], payload["items"])
        self.assertIsNone(payload["error"])
        self.assertIn("jev_unavailable", log)

    def test_auth_failure_blocks_the_batch(self):
        wait, calls, _ = self.run_worker(FakeClient(fail="jev_auth"), self.batch())
        self.assertEqual(jev_worker.BLOCKED_SECONDS, wait)
        self.assertEqual("jev_auth", calls[-1][1]["error"])

    def test_missing_key_blocks_without_asking(self):
        calls = []

        def command(root, name, payload=None):
            calls.append((name, payload))
            return self.batch() if name == "jev-claim" else {"completed": 0, "failed": 1}

        with contextlib.redirect_stdout(io.StringIO()):
            wait = jev_worker.run_once("/nonexistent", command=command)
        self.assertEqual(jev_worker.BLOCKED_SECONDS, wait)
        self.assertEqual("jev_key_unavailable", calls[-1][1]["error"])


class SettingsTests(unittest.TestCase):
    def test_lease_covers_a_batch(self):
        with self.assertRaises(ValueError):
            JevSettings(batch_size=10, timeout_seconds=60, lease_seconds=600)

    def test_filter_mode_is_opt_in_and_validated(self):
        self.assertEqual("shadow", JevSettings().mode)
        self.assertEqual(30, JevSettings().filter_wait_minutes)
        for bad in ({"mode": "apply"}, {"filter_wait_minutes": 0}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                JevSettings(**bad)

    def test_only_enabled_filter_mode_gates_codex(self):
        from datetime import UTC, datetime

        now = datetime(2026, 12, 15, tzinfo=UTC)
        self.assertEqual(("", ()), jev_shadow.codex_gate(config(), now))
        disabled = SimpleNamespace(jev=JevSettings(mode="filter"))
        self.assertEqual(("", ()), jev_shadow.codex_gate(disabled, now))
        self.assertEqual(0, jev_shadow.apply_filter(None, config(), now))
        sql, params = jev_shadow.codex_gate(config(mode="filter", filter_wait_minutes=20), now)
        self.assertEqual(1, sql.count("%s"))
        self.assertEqual((datetime(2026, 12, 14, 23, 40, tzinfo=UTC),), params)


if __name__ == "__main__":
    unittest.main()
