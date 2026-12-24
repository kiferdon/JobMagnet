"""Synthetic calibration contracts; these do not simulate model inference."""

from hashlib import sha256
import json
import unittest

from job_watcher.matcher.semantic import build_prompt, semantic_key, validate_results
from tests.unit.test_semantic import answer, item, options, profiles


class ProfessionalFitCalibrationTests(unittest.TestCase):
    def test_combined_prompt_separates_readiness_from_unknown_post_fields(self):
        prompt = build_prompt([item()], profiles()).rsplit("\n", 1)[0]
        for lesson in [
            "missing vacancy information",
            "missing candidate evidence for a stated central qualification",
            "75% missing",
            "not a minimum of 75% met",
            "list order is only a hint",
            "C++ does not prove security-patch experience",
            "optional prior leadership",
            "technical decisions, code reviews or helping peers",
            "missing currency or pay period",
            "never fabricate a hard criterion or blocker",
        ]:
            with self.subTest(lesson=lesson):
                self.assertIn(lesson, prompt)

    def test_current_and_legacy_compatibility_keys_cannot_reuse_old_fit_scores(self):
        ps, opts = profiles(), options()
        for version in ["semantic-v3-combined", "semantic-v2"]:
            old = dict(
                text="C++ role",
                profiles=[p.model_dump(mode="json") for p in ps],
                version=version,
                model=opts.model,
                reasoning=opts.reasoning,
            )
            old_key = sha256(
                json.dumps(old, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            with self.subTest(version=version):
                self.assertNotEqual(old_key, semantic_key("C++ role", ps, opts, _version=version))

    def test_low_readiness_score_preserves_unknowns_without_creating_blockers(self):
        value = answer()
        judgment = value["profiles"][0]
        judgment.update(
            score="0.25",
            category="potential",
            explanation="Central runtime expertise is unconfirmed; C++ alone is insufficient.",
            concerns=[dict(kind="unknown", reason="Runtime internals not evidenced", evidence="")],
        )
        good, errors = validate_results({"items": [value]}, [item()], profiles(), options())
        self.assertFalse(errors)
        result = good["a"][0]
        self.assertEqual(str(result.score), "0.25")
        self.assertFalse(result.violated)
        self.assertEqual(result.category, "potential")

    def test_fit_gap_cannot_authorize_an_unconfigured_shared_policy_blocker(self):
        from tests.unit.test_search_policy import policy_profile

        value = answer()
        judgment = value["profiles"][0]
        judgment["criteria"].append(dict(id="r1", outcome="matched", evidence="remotely"))
        judgment.update(
            score="0.25",
            category="rejected",
            concerns=[dict(kind="blocker", reason="Unproven runtime expertise", evidence="C++")],
        )
        good, errors = validate_results({"items": [value]}, [item()], [policy_profile()], options())
        self.assertFalse(good)
        self.assertIn("a", errors)
