"""Assistant read rounds: SQL guard, contracts, bounded loop and untrusted-row handling."""

import os
from pathlib import Path
import stat
import tempfile
import unittest

from pydantic import ValidationError

from job_watcher.config_assistant import AssistantSettings
from job_watcher.contracts.assistant import AssistantPlan
from tests.unit.test_assistant_interpretation import assistant_claim


def read(key="q1", sql="SELECT vacancy_id FROM assistant_vacancies", service="matcher"):
    return {"kind": "read_data", "key": key, "service": service, "sql": sql, "purpose": "Vacancies"}


READ_CONTEXT = {"runtime": {}, "references": {}, "read": {"catalog": {"matcher": {}}}}


def plan(*actions, needs_results=False, question=None):
    return AssistantPlan.model_validate(
        {"actions": list(actions), "question": question, "needs_results": needs_results}
    )


class Bridge:
    def __init__(self, results=None):
        self.results = results or {}
        self.calls = []

    def invoke(self, service, operation, payload=None):
        self.calls.append((service, operation, payload))
        if operation == "read_data":
            value = self.results.get(payload["sql"])
            if isinstance(value, Exception):
                raise value
            return value or {"columns": ["n"], "rows": [[1]], "row_count": 1, "truncated": False}
        if operation == "show_results":
            return {"state": "applied", "text": "shown", "payload": payload}
        raise AssertionError(operation)


class SqlGuardTests(unittest.TestCase):
    def test_only_one_select_or_with_statement_is_accepted(self):
        from job_watcher.assistant.reads import ReadRejected, guard_sql

        self.assertEqual(guard_sql("  SELECT 1 "), "SELECT 1")
        self.assertEqual(
            guard_sql("with x AS (SELECT 1) SELECT * FROM x"),
            "with x AS (SELECT 1) SELECT * FROM x",
        )
        for sql in [
            "",
            "   ",
            "SELECT 1; DROP TABLE vacancies",
            "DELETE FROM vacancies",
            "UPDATE x SET y=1",
            "SET ROLE matcher_runtime",
            "selector",
            "SELECT 1\x00",
            "SELECT " + "x" * 4000,
        ]:
            with self.subTest(sql=sql[:40]), self.assertRaises(ReadRejected):
                guard_sql(sql)

    def test_rejected_and_unconfigured_reads_return_error_codes(self):
        from job_watcher.assistant.reads import run_read

        self.assertEqual(run_read({}, "matcher", "DELETE FROM x")["error_code"], "read_not_select")
        self.assertEqual(run_read({}, "matcher", "SELECT 1")["error_code"], "read_unavailable")
        self.assertEqual(
            run_read({"JOB_WATCHER_ASSISTANT_DSN": "postgresql://x/y"}, "web_reader", "SELECT 1")[
                "error_code"
            ],
            "read_unavailable",
        )

    def test_cells_are_json_safe_and_capped(self):
        from datetime import UTC, datetime
        from decimal import Decimal
        from uuid import UUID

        from job_watcher.assistant.reads import MAX_CELL_CHARACTERS, _cap, _cell

        ident = UUID(int=5)
        self.assertEqual(
            _cell([Decimal("0.75"), ident, datetime(2026, 1, 2, tzinfo=UTC), b"x", None]),
            ["0.75", str(ident), "2026-01-02T00:00:00+00:00", "[binary]", None],
        )
        self.assertEqual(len(_cap("y" * 5000)), MAX_CELL_CHARACTERS + 1)
        self.assertEqual(_cap({"a": ["z" * 3000]})["a"][0][-1], "…")


class ReadContractTests(unittest.TestCase):
    def test_plan_that_needs_results_contains_only_reads(self):
        self.assertTrue(plan(read(), needs_results=True).needs_results)
        answer = {"kind": "answer", "key": "a", "text": "x"}
        for actions, question in [((read(), answer), None), ((), None), ((read(),), "Which?")]:
            with self.subTest(actions=actions), self.assertRaises(ValidationError):
                plan(*actions, needs_results=True, question=question)

    def test_old_saved_plans_still_validate(self):
        saved = {"actions": [{"kind": "answer", "key": "a", "text": "x"}], "question": None}
        self.assertFalse(AssistantPlan.model_validate(saved).needs_results)

    def test_read_and_show_fields_are_bounded(self):
        with self.assertRaises(ValidationError):
            plan(read(service="web_reader"))
        with self.assertRaises(ValidationError):
            plan(read(sql="S" * 4001))
        show = {"kind": "show_results", "key": "s", "read_key": "q1", "title": "T"}
        self.assertEqual(plan(read(), show).actions[1].format, "list")
        with self.assertRaises(ValidationError):
            plan(read(), {**show, "columns": ["vacancy_id; DROP"]})

    def test_settings_bound_rounds(self):
        self.assertEqual(AssistantSettings().max_read_rounds, 4)
        self.assertTrue(AssistantSettings().read_enabled)
        for value in [0, 7]:
            with self.assertRaises(ValidationError):
                AssistantSettings(max_read_rounds=value)


class ReadLoopTests(unittest.TestCase):
    def run_loop(self, plans, *, claim=None, bridge=None):
        from job_watcher.assistant.read_loop import interpret_with_reads

        seen, saved = [], []
        plans = list(plans)

        def interpret(context):
            seen.append(context)
            return plans.pop(0), {"input_tokens": 10, "output_tokens": 2}

        result = interpret_with_reads(
            claim or assistant_claim(), READ_CONTEXT, bridge or Bridge(), interpret, saved.append
        )
        return result, seen, saved

    def test_reads_run_then_model_answers_from_observations(self):
        answer = plan({"kind": "answer", "key": "a", "text": "Two"})
        (final, observations, usage), seen, saved = self.run_loop(
            [plan(read(), needs_results=True), answer]
        )
        self.assertEqual(final, answer)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["round"], 0)
        self.assertEqual(saved[0]["reads"][0]["result"]["rows"], [[1]])
        self.assertEqual(seen[1]["observations"][0]["reads"][0]["key"], "q1")
        self.assertTrue(seen[0]["read_rounds"]["more_reads_allowed"])
        self.assertEqual(usage, {"input_tokens": 20, "output_tokens": 4})

    def test_round_limit_tells_the_model_and_stops_reading(self):
        claim = assistant_claim(settings=AssistantSettings(enabled=True, max_read_rounds=1))
        (final, observations, _), seen, saved = self.run_loop(
            [plan(read(), needs_results=True), plan(read(key="q2"), needs_results=True)],
            claim=claim,
        )
        self.assertEqual(len(saved), 1)
        self.assertFalse(seen[1]["read_rounds"]["more_reads_allowed"])
        self.assertEqual(final.actions[0].key, "read_limit")

    def test_resume_starts_after_saved_rounds(self):
        claim = assistant_claim(
            settings=AssistantSettings(enabled=True, max_read_rounds=2),
            observations=[{"round": 0, "reads": []}, {"round": 1, "reads": []}],
        )
        answer = plan({"kind": "answer", "key": "a", "text": "x"})
        (final, observations, _), seen, saved = self.run_loop([answer], claim=claim)
        self.assertEqual(final, answer)
        self.assertEqual(saved, [])
        self.assertFalse(seen[0]["read_rounds"]["more_reads_allowed"])
        self.assertEqual(len(observations), 2)

    def test_disabled_reads_get_no_round(self):
        claim = assistant_claim(settings=AssistantSettings(enabled=True, read_enabled=False))
        (final, _, _), _, saved = self.run_loop([plan(read(), needs_results=True)], claim=claim)
        self.assertEqual(saved, [])
        self.assertEqual(final.actions[0].key, "read_limit")

    def test_missing_read_catalog_gets_no_round(self):
        from job_watcher.assistant.read_loop import interpret_with_reads

        saved = []
        final, _, _ = interpret_with_reads(
            assistant_claim(),
            {"runtime": {}},
            Bridge(),
            lambda context: (plan(read(), needs_results=True), {}),
            saved.append,
        )
        self.assertEqual(saved, [])
        self.assertEqual(final.actions[0].key, "read_limit")

    def test_cyrillic_rows_are_bounded_at_their_escaped_size(self):
        import json

        from job_watcher.assistant.read_loop import MAX_ROUND_CHARACTERS, _bounded
        from job_watcher.telegram_bot.assistant_repository import MAX_OBSERVATION_BYTES

        rows = [["вакансия" * 500] for _ in range(200)]
        reads = _bounded([{"key": "q", "result": {"columns": ["c"], "rows": rows}}])
        self.assertLessEqual(len(json.dumps(reads)), MAX_ROUND_CHARACTERS)
        self.assertLess(6 * MAX_ROUND_CHARACTERS, MAX_OBSERVATION_BYTES)

    def test_service_failure_becomes_an_observation(self):
        bridge = Bridge({"SELECT vacancy_id FROM assistant_vacancies": RuntimeError("down")})
        answer = plan({"kind": "answer", "key": "a", "text": "x"})
        _, _, saved = self.run_loop([plan(read(), needs_results=True), answer], bridge=bridge)
        self.assertEqual(saved[0]["reads"][0]["result"]["error_code"], "read_unavailable")

    def test_large_rounds_and_model_input_are_trimmed(self):
        from job_watcher.assistant.read_loop import _bounded, round_context

        rows = [["x" * 1000] for _ in range(200)]
        reads = _bounded(
            [{"key": "q", "result": {"columns": ["c"], "rows": rows, "row_count": 200}}]
        )
        self.assertTrue(reads[0]["result"]["truncated"])
        self.assertLess(len(str(reads)), 130000)
        settings = AssistantSettings(enabled=True, max_input_characters=20000)
        value = round_context(
            {"references": {"a": "b" * 5000}},
            [{"round": 0, "reads": reads}],
            settings,
            "question",
            final=False,
        )
        self.assertLess(len(str(value)), 20000)
        self.assertTrue(value["observations"][0]["reads"][0]["result"]["trimmed_for_model_input"])
        self.assertEqual(reads[0]["result"]["row_count"], len(reads[0]["result"]["rows"]))


class FinalPlanTests(unittest.TestCase):
    def execute(self, final, *, observations=(), bridge=None, claim=None, context=READ_CONTEXT):
        from job_watcher.assistant.actions import execute_assistant_plan

        checkpoints = []
        result = execute_assistant_plan(
            Path("."),
            claim or assistant_claim(),
            final,
            bridge or Bridge(),
            context=context,
            observations=observations,
            checkpoint=lambda key, outcome: checkpoints.append(key),
        )
        return result, checkpoints

    def test_show_results_uses_saved_rows_without_retyping(self):
        observations = [
            {
                "round": 0,
                "reads": [
                    {
                        "key": "q1",
                        "service": "matcher",
                        "purpose": "p",
                        "sql": "SELECT 1",
                        "result": {"columns": ["vacancy_id"], "rows": [["v1"]], "truncated": False},
                    }
                ],
            }
        ]
        bridge = Bridge()
        show = {
            "kind": "show_results",
            "key": "s",
            "read_key": "q1",
            "title": "T",
            "format": "digest",
        }
        result, _ = self.execute(plan(show), observations=observations, bridge=bridge)
        service, operation, payload = bridge.calls[0]
        self.assertEqual((service, operation), ("telegram_bot", "show_results"))
        self.assertEqual(payload["rows"], [["v1"]])
        self.assertEqual(result["state"], "applied")

    def test_final_plan_read_feeds_show_results_and_unknown_key_fails(self):
        bridge = Bridge()
        show = {"kind": "show_results", "key": "s", "read_key": "q1", "title": "T"}
        result, order = self.execute(plan(show, read()), bridge=bridge)
        self.assertEqual(order, ["q1", "s"])
        self.assertEqual([c[1] for c in bridge.calls], ["read_data", "show_results"])
        missing = {**show, "read_key": "nope"}
        result, _ = self.execute(plan(missing), bridge=Bridge())
        self.assertEqual(result["state"], "partially_failed")

    def test_read_without_display_still_replies(self):
        bridge = Bridge(
            {
                "SELECT count(*) FROM assistant_vacancies": {
                    "columns": ["count"],
                    "rows": [[7]],
                    "row_count": 1,
                    "truncated": False,
                }
            }
        )
        result, _ = self.execute(
            plan(read(sql="SELECT count(*) FROM assistant_vacancies")), bridge=bridge
        )
        self.assertEqual(result["state"], "applied")
        self.assertEqual(result["text"], "Vacancies: 1 row — 7.")

    def test_reads_are_refused_when_turned_off_or_unavailable(self):
        off = assistant_claim(settings=AssistantSettings(enabled=True, read_enabled=False))
        show = {"kind": "show_results", "key": "s", "read_key": "q1", "title": "T"}
        for claim, context in [(off, READ_CONTEXT), (None, {"references": {}})]:
            bridge = Bridge()
            result, _ = self.execute(
                plan(read(), show), bridge=bridge, claim=claim, context=context
            )
            self.assertEqual(bridge.calls, [])
            self.assertEqual(result["state"], "partially_failed")
            self.assertIn("turned off", result["text"])

    def test_immediate_changes_after_reads_need_confirmation(self):
        preference = {
            "kind": "change_preference",
            "key": "p",
            "domain": "matching",
            "scope": "global",
            "target": None,
            "mode": "soft",
            "text": "Prefer remote",
        }
        final = plan(read(), preference)
        bridge = Bridge()
        result, _ = self.execute(final, bridge=bridge)
        self.assertEqual(result["state"], "needs_clarification")
        self.assertIn("did not apply this change automatically", result["text"])
        self.assertIn("Reply yes to confirm", result["question"])
        self.assertNotIn("apply_action", [c[1] for c in bridge.calls])


class LocalEnvTests(unittest.TestCase):
    def test_existing_env_gains_only_read_passwords_of_configured_services(self):
        import scripts.create_local_env as module

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text(
                "POSTGRES_PASSWORD=keep\nMATCHER_RUNTIME_PASSWORD=m\n"
                "TELEGRAM_BOT_RUNTIME_PASSWORD=t\nMATCHER_ASSISTANT_PASSWORD=mine"
            )
            os.chmod(path, 0o600)
            added = module.add_missing(path)
            content = path.read_text()
            self.assertEqual(added, 1)
            self.assertIn("POSTGRES_PASSWORD=keep\n", content)
            self.assertIn("MATCHER_ASSISTANT_PASSWORD=mine\n", content)
            self.assertEqual(content.count("MATCHER_ASSISTANT_PASSWORD="), 1)
            self.assertIn("TELEGRAM_BOT_ASSISTANT_PASSWORD=", content)
            # The optional writer stays off when the owner never configured it.
            self.assertNotIn("APPLICATION_WRITER", content)
            self.assertNotIn("WEB_READER", content)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(module.add_missing(path), 0)


if __name__ == "__main__":
    unittest.main()
