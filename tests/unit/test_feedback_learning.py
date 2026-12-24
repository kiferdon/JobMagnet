"""Owner feedback is scoped policy, distinct from untrusted vacancy prose."""

import unittest
from tests.unit.test_semantic import answer, item, profiles, options


class FeedbackLearningTests(unittest.TestCase):
    def rule(self, mode="hard", revision=1):
        return dict(
            rule_id="feedback:1",
            revision=revision,
            mode=mode,
            condition="Exclude mandatory on-site work",
            profile_ids=["synthetic-cpp"],
        )

    def test_rule_revision_and_withdrawal_change_cache_identity(self):
        from job_watcher.matcher.semantic import semantic_key

        base = semantic_key("C++ on-site", profiles(), options())
        hard = semantic_key("C++ on-site", profiles(), options(), feedback_rules=[self.rule()])
        self.assertNotEqual(base, hard)
        self.assertNotEqual(
            hard,
            semantic_key(
                "C++ on-site", profiles(), options(), feedback_rules=[self.rule(revision=2)]
            ),
        )
        self.assertEqual(
            base, semantic_key("C++ on-site", profiles(), options(), feedback_rules=[])
        )

    def test_hard_exclusion_with_source_evidence_forces_rejection_even_with_high_model_score(self):
        from job_watcher.matcher.semantic import validate_results

        vacancy = item(text="C++ role. Mandatory on-site work.")
        vacancy["feedback_rules"] = [self.rule()]
        result = answer()
        result["profiles"][0]["feedback_effects"] = [
            dict(rule_id="feedback:1", outcome="excluded", evidence="Mandatory on-site work.")
        ]
        good, errors = validate_results({"items": [result]}, [vacancy], profiles(), options())
        self.assertEqual(errors, {})
        self.assertEqual(good["a"][0].category, "rejected")
        self.assertEqual(good["a"][0].score, 0)
        self.assertIn("feedback:1", good["a"][0].feedback_applied)

    def test_soft_preferences_cannot_become_hard_exclusions_or_borrow_other_source_quotes(self):
        from job_watcher.matcher.semantic import validate_results

        vacancy = item(text="C++ role. Mandatory on-site work.")
        vacancy["feedback_rules"] = [self.rule(mode="soft")]
        result = answer()
        result["profiles"][0]["feedback_effects"] = [
            dict(rule_id="feedback:1", outcome="excluded", evidence="Mandatory on-site work.")
        ]
        good, errors = validate_results({"items": [result]}, [vacancy], profiles(), options())
        self.assertFalse(good)
        self.assertIn("a", errors)
        result["profiles"][0]["feedback_effects"][0]["outcome"] = "penalized"
        result["profiles"][0]["score"] = "0.70"
        good, errors = validate_results({"items": [result]}, [vacancy], profiles(), options())
        self.assertEqual(errors, {})
        self.assertNotEqual(good["a"][0].category, "rejected")
        result["profiles"][0]["feedback_effects"][0]["evidence"] = "Another vacancy quote"
        self.assertIn(
            "a", validate_results({"items": [result]}, [vacancy], profiles(), options())[1]
        )

    def test_interpretation_defaults_hard_but_requires_clarification_for_vague_comments(self):
        from job_watcher.matcher.feedback_learning import (
            interpretation_prompt,
            validate_interpretation,
        )

        prompt = interpretation_prompt(
            {"text": "Not for me", "profiles": [{"id": "cpp", "name": "C++"}]}
        )
        self.assertIn("hard exclusions by default", prompt)
        self.assertIn("clarification", prompt)
        result = validate_interpretation(
            {
                "status": "clarification",
                "rules": [],
                "question": "Which requirement should exclude similar jobs?",
            },
            ["cpp"],
        )
        self.assertEqual(result.status, "clarification")
        with self.assertRaises(ValueError):
            validate_interpretation(
                {
                    "status": "learned",
                    "rules": [
                        {
                            "mode": "hard",
                            "condition": "Exclude on-site work",
                            "profile_ids": ["another"],
                        }
                    ],
                    "question": None,
                },
                ["cpp"],
            )

    def test_worker_interprets_feedback_instead_of_evaluating_a_vacancy(self):
        from pathlib import Path
        import tempfile
        from job_watcher.dashboard.codex_worker import run_once

        calls = []

        def command(root, name, payload=None):
            calls.append((name, payload))
            if name == "codex-claim":
                return {
                    "kind": "feedback",
                    "token": "test-token",
                    "feedback": {"text": "No mandatory on-site roles"},
                    "options": options().model_dump(mode="json"),
                }
            return {"completed": 1}

        class Client:
            def __init__(self, config):
                pass

            def interpret_feedback(self, data):
                return {"status": "clarification", "rules": [], "question": "All profiles?"}, {
                    "input_tokens": 20
                }

        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(run_once(Path(directory), command=command, client_factory=Client))
        self.assertEqual(calls[-1][0], "codex-complete")
        self.assertEqual(calls[-1][1]["response"]["status"], "clarification")

    def test_card_explains_when_owner_feedback_changes_a_score(self):
        from job_watcher.matcher.semantic import validate_results
        from job_watcher.telegram_bot.rendering import render_live_notification
        from tests.live_helpers import make_live_evaluation

        vacancy = item(text="C++ role. Mandatory on-site work.")
        vacancy["feedback_rules"] = [self.rule()]
        response = answer()
        response["profiles"][0]["feedback_effects"] = [
            {"rule_id": "feedback:1", "outcome": "excluded", "evidence": "Mandatory on-site work."}
        ]
        good, _ = validate_results({"items": [response]}, [vacancy], profiles(), options())
        evaluation = make_live_evaluation().model_copy(update={"profile_results": good["a"]})
        body = render_live_notification(evaluation, "Asia/Yekaterinburg")
        self.assertIn("Your feedback", body)
        self.assertIn("mandatory on-site", body)

    def test_generic_blocker_cannot_bypass_a_soft_preference(self):
        from job_watcher.matcher.semantic import validate_results

        vacancy = item(text="C++ role. Mandatory on-site work.")
        vacancy["feedback_rules"] = [self.rule(mode="soft")]
        response = answer()
        judgment = response["profiles"][0]
        judgment["score"] = "0.70"
        judgment["feedback_effects"] = [
            {"rule_id": "feedback:1", "outcome": "penalized", "evidence": "Mandatory on-site work."}
        ]
        judgment["concerns"] = [
            {
                "kind": "blocker",
                "reason": "Owner prefers remote work",
                "evidence": "Mandatory on-site work.",
            }
        ]
        good, errors = validate_results({"items": [response]}, [vacancy], profiles(), options())
        self.assertFalse(good)
        self.assertIn("a", errors)

    def test_soft_rule_keeps_an_independently_violated_configured_requirement(self):
        from job_watcher.matcher.semantic import validate_results

        vacancy = item(text="Rust role. Mandatory on-site work.")
        vacancy["feedback_rules"] = [self.rule(mode="soft")]
        response = answer()
        judgment = response["profiles"][0]
        judgment["score"] = "0.70"
        judgment["criteria"] = [{"id": "r0", "outcome": "mismatched", "evidence": "Rust"}]
        judgment["feedback_effects"] = [
            {"rule_id": "feedback:1", "outcome": "penalized", "evidence": "Mandatory on-site work."}
        ]
        judgment["concerns"] = [
            {
                "kind": "blocker",
                "reason": "Required C++ is not offered",
                "evidence": "Rust",
                "criterion_ids": ["r0"],
                "feedback_rule_ids": [],
            }
        ]
        good, errors = validate_results({"items": [response]}, [vacancy], profiles(), options())
        self.assertFalse(errors)
        self.assertEqual(good["a"][0].category, "rejected")

    def test_model_output_schema_requires_every_property_including_optional_wire_fields(self):
        from job_watcher.matcher.semantic import output_schema

        def inspect(value):
            if isinstance(value, dict):
                if "properties" in value:
                    self.assertEqual(set(value["required"]), set(value["properties"]))
                self.assertNotIn("default", value)
                for child in value.values():
                    inspect(child)
            elif isinstance(value, list):
                for child in value:
                    inspect(child)

        inspect(output_schema())


class OwnerLocationTests(unittest.TestCase):
    """/location narrows the one work_options criterion; it is never a separate rule."""

    def profile(self, **operand):
        import json

        from job_watcher.contracts.live import LiveProfile
        from tests.live_helpers import live_profile_data

        data = live_profile_data()
        data["required"] = data["required"][:1] + [
            dict(
                field="work_options",
                operator="any_of",
                operand=dict(allowed_countries=["AM", "CY", "RU"], **operand),
                weight="0",
            )
        ]
        return LiveProfile.model_validate_json(json.dumps(data))

    def location(self, **narrowing):
        from job_watcher.matcher.search_settings import LOCATION_MODE, LOCATION_RULE_ID

        return dict(
            rule_id=LOCATION_RULE_ID,
            revision=3,
            mode=LOCATION_MODE,
            work_options=narrowing or {"onsite_countries": ["AM", "RU"]},
            profile_ids=["synthetic-cpp"],
        )

    def test_location_is_part_of_work_options_in_prompt_and_cache_key(self):
        from job_watcher.matcher.screening import build_compact_prompt
        from job_watcher.matcher.semantic import semantic_key

        vacancy = item(text="C++ role on-site in Limassol.")
        vacancy["feedback_rules"] = [self.location()]
        prompt = build_compact_prompt([vacancy], [self.profile()])
        self.assertIn('"onsite_countries":["AM","RU"]', prompt)
        self.assertNotIn("owner:location", prompt)
        narrowed = semantic_key("C++", [self.profile(onsite_countries=["AM", "RU"])], options())
        self.assertEqual(
            semantic_key("C++", [self.profile()], options(), feedback_rules=[self.location()]),
            narrowed,
        )
        self.assertNotEqual(semantic_key("C++", [self.profile()], options()), narrowed)

    def test_location_mismatch_rejects_through_work_options_and_keeps_the_score(self):
        from job_watcher.matcher.semantic import validate_results

        vacancy = item(text="C++ role. Mandatory on-site work in Limassol.")
        vacancy["feedback_rules"] = [self.location()]
        result = answer()
        result["profiles"][0]["criteria"] = [
            dict(id="r0", outcome="unknown", evidence=""),
            dict(id="r1", outcome="mismatched", evidence="Mandatory on-site work in Limassol."),
        ]
        good, errors = validate_results({"items": [result]}, [vacancy], [self.profile()], options())
        self.assertEqual(errors, {})
        judged = good["a"][0]
        self.assertEqual((judged.eligibility, judged.category), ("failed", "rejected"))
        self.assertEqual(str(judged.score), "0.90")
        self.assertEqual(judged.score_state, "scored")
        self.assertEqual(judged.feedback_applied, [])

    def test_batch_items_must_share_one_location_setting(self):
        from job_watcher.matcher.screening import build_compact_prompt

        first, second = item("a"), item("b")
        first["feedback_rules"] = [self.location()]
        with self.assertRaises(ValueError):
            build_compact_prompt([first, second], [self.profile()])

    def test_on_site_countries_must_be_allowed(self):
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            self.profile(onsite_countries=["PL"])


class CompensationEquivalentTests(unittest.TestCase):
    def criterion(self):
        from job_watcher.contracts.live import LiveCriterion

        return LiveCriterion.model_validate(
            dict(
                field="compensation",
                operator="at_least",
                operand=dict(
                    amount="3000",
                    currency="USD",
                    period="month",
                    basis="gross",
                    equivalents={"RUB": "270000"},
                ),
            )
        )

    def test_pay_is_compared_only_in_its_own_currency(self):
        from types import SimpleNamespace

        from job_watcher.contracts.live import CompensationRange
        from job_watcher.domain.evaluation_live import criterion_truth

        def truth(minimum, maximum, currency):
            pay = CompensationRange(
                minimum=minimum, maximum=maximum, currency=currency, period="month", basis="gross"
            )
            return criterion_truth(SimpleNamespace(compensation=pay), self.criterion())

        self.assertFalse(truth("40000", "60000", "RUB"))
        self.assertTrue(truth("300000", None, "RUB"))
        self.assertTrue(truth("3500", None, "USD"))
        self.assertIsNone(truth("2000", "4000", "EUR"))

    def test_equivalents_serialize_and_reject_the_main_currency(self):
        from pydantic import ValidationError

        from job_watcher.contracts.live import LiveCriterion

        data = self.criterion().model_dump(mode="json")
        self.assertEqual(data["operand"]["equivalents"], {"RUB": "270000"})
        data["operand"]["equivalents"] = {"USD": "1"}
        with self.assertRaises(ValidationError):
            LiveCriterion.model_validate(data)
        plain = dict(data, operand=dict(data["operand"], equivalents={}))
        self.assertNotIn(
            "equivalents", LiveCriterion.model_validate(plain).model_dump(mode="json")["operand"]
        )

    def test_model_is_told_to_compare_without_conversion(self):
        from job_watcher.matcher.semantic import build_legacy_prompt

        self.assertIn("never convert between currencies", build_legacy_prompt([], profiles()))
