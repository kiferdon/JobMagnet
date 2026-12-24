from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from job_watcher.config import load_config
from job_watcher.contracts.live import LiveProfile
from tests.live_helpers import live_config_data, live_profile_data


def work_policy():
    return dict(
        allowed_countries=["NZ", "AM"],
        easy_authorization_countries=["AM"],
        contractor_countries=["AM"],
        europe_includes=["AM"],
        held_authorizations=[],
        remote_without_geography="worldwide",
        employer_relocation=True,
    )


def policy_profile():
    return LiveProfile.model_validate_json(
        json.dumps(
            live_profile_data(
                required=[
                    dict(field="skills", operator="all_of", operand=["C++"]),
                    dict(field="work_options", operator="any_of", operand=work_policy()),
                ],
                declared_fields=["skills", "work_options"],
                professional_focus="C++ software engineering",
            )
        )
    )


class SearchConfigurationTests(unittest.TestCase):
    def test_remote_region_exclusions_are_separate_from_allowed_countries(self):
        from job_watcher.contracts.search_policy import WorkOptionsPolicy

        value = dict(work_policy(), excluded_remote_regions=["EU", "EEA"])
        policy = WorkOptionsPolicy.model_validate_json(json.dumps(value))
        self.assertEqual(policy.excluded_remote_regions, ["EU", "EEA"])
        value["excluded_remote_regions"] = ["EU", "EU"]
        with self.assertRaises(ValueError):
            WorkOptionsPolicy.model_validate_json(json.dumps(value))

    def setup_config(self, root):
        (root / "profiles").mkdir()
        profile = live_profile_data(professional_focus="C++ software engineering")
        (root / "profiles/synthetic-cpp.json").write_text(json.dumps(profile))
        shared = dict(
            version=1,
            work_options=work_policy(),
            required=[dict(field="experience_years_min", operator="at_most", operand="8")],
        )
        (root / "policy.json").write_text(json.dumps(shared))
        (root / "facts.md").write_text(
            "# Candidate experience\nInventory-Version: 1\n\n"
            "## confirmed-skill\nStatus: confirmed\nKind: skill\nLanguage: en\n"
            "Source: resume:test\nText:\nBuilt a synthetic C++ compiler.\n\n"
            "## pending-skill\nStatus: needs_confirmation\nKind: skill\nLanguage: en\n"
            "Source: owner:test\nText:\nUNCONFIRMED SECRET SKILL\n"
        )
        for path in root.rglob("*"):
            if path.is_file():
                path.chmod(0o600)
        data = live_config_data(codex={"enabled": True})
        del data["profiles"]
        data.update(
            profile_directory="profiles",
            active_profiles=["synthetic-cpp"],
            shared_policy_file="policy.json",
            candidate_facts_file="facts.md",
        )
        path = root / "live.json"
        path.write_text(json.dumps(data))
        return path

    def test_shared_policy_and_confirmed_inventory_resolve_only_into_matcher(self):
        from scripts.prepare_live_runtime import scoped_configurations
        from job_watcher.matcher.semantic import build_prompt

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = load_config(self.setup_config(root), {})
            p = config.profiles[0]
            self.assertEqual(
                [r.field for r in p.required], ["skills", "experience_years_min", "work_options"]
            )
            self.assertEqual(len(p.candidate.facts), 1)
            self.assertEqual(p.candidate.facts[0].fact_id, "confirmed-skill")
            self.assertEqual(p.policy_version, 1)
            scoped = scoped_configurations(config)
            self.assertIn("Built a synthetic C++ compiler.", json.dumps(scoped["matcher"]))
            for service, value in scoped.items():
                self.assertNotIn("UNCONFIRMED SECRET SKILL", json.dumps(value))
                if service != "matcher":
                    self.assertNotIn("Built a synthetic C++ compiler.", json.dumps(value))
            prompt = build_prompt(
                [dict(id="a", text="C++ remote")], [p, p.model_copy(update={"id": "b"})]
            )
            self.assertEqual(prompt.count("Built a synthetic C++ compiler."), 1)

    def test_legacy_profile_serialization_has_no_new_empty_fields(self):
        data = LiveProfile.model_validate_json(json.dumps(live_profile_data())).model_dump(
            mode="json"
        )
        for field in ("candidate", "professional_focus", "policy_version"):
            self.assertNotIn(field, data)

    def test_candidate_changes_invalidate_profile_and_semantic_fingerprints(self):
        from job_watcher.matcher.repository import profile_fingerprint, assert_profile_unchanged
        from job_watcher.matcher.semantic import semantic_key
        from job_watcher.contracts.semantic import CodexSettings

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = self.setup_config(root)
            before = load_config(path, {}).profiles
            facts = root / "facts.md"
            facts.write_text(
                facts.read_text().replace("synthetic C++ compiler", "synthetic C++ database")
            )
            after = load_config(path, {}).profiles
            self.assertNotEqual(profile_fingerprint(before[0]), profile_fingerprint(after[0]))
            with self.assertRaisesRegex(ValueError, "version reused"):
                assert_profile_unchanged(profile_fingerprint(before[0]), after[0])
            self.assertNotEqual(
                semantic_key("C++", before, CodexSettings()),
                semantic_key("C++", after, CodexSettings()),
            )

    def test_duplicate_shared_fields_and_unsafe_fact_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = self.setup_config(root)
            (root / "facts.md").chmod(0o644)
            with self.assertRaises(ValueError):
                load_config(path, {})
            (root / "facts.md").chmod(0o600)
            policy_path = root / "policy.json"
            shared = json.loads(policy_path.read_text())
            shared["required"].append(dict(field="skills", operator="all_of", operand=["Rust"]))
            policy_path.write_text(json.dumps(shared))
            with self.assertRaises(ValueError):
                load_config(path, {})

    def test_shared_routes_cannot_fall_back_to_flat_rules_when_codex_is_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.setup_config(Path(directory))
            data = json.loads(path.read_text())
            data["codex"] = {"enabled": False}
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                load_config(path, {})


class MatcherFactTests(unittest.TestCase):
    def test_template_addendum_is_folded_into_its_role(self):
        from job_watcher.application_writer.experience import parse_experience
        from job_watcher.config_search import matcher_facts

        inventory = parse_experience(
            b"# Candidate experience\nInventory-Version: 1\n\n"
            b"## synthetic-role\nStatus: confirmed\nKind: experience\nLanguage: en\n"
            b"Scope: role:synthetic-2024\nSource: resume:a\nText:\nBuilt a C++ engine.\n\n"
            b"## synthetic-role-engine\nStatus: confirmed\nKind: experience\nLanguage: en\n"
            b"Scope: role:synthetic-2024\nTemplates: gamedev\nSource: resume:b\nText:\n"
            b"Used a synthetic engine framework.\n\n"
            b"## synthetic-engine-skill\nStatus: confirmed\nKind: skill\nLanguage: en\n"
            b"Templates: gamedev\nSource: resume:b\nText:\nSynthetic engine scripting.\n"
        )
        facts = matcher_facts(inventory.confirmed_facts)
        self.assertEqual(
            ["synthetic-role", "synthetic-engine-skill"], [f["fact_id"] for f in facts]
        )
        self.assertEqual(
            "Built a C++ engine.\nUsed a synthetic engine framework.", facts[0]["text"]
        )
        self.assertEqual(["resume:a", "resume:b"], facts[0]["sources"])
        self.assertNotIn("templates", facts[1])


class EligibilityRoutingTests(unittest.TestCase):
    def result(self, ident="a", score="0.95", eligibility="passed"):
        return dict(profile_id=ident, profile_version=1, score=score, eligibility=eligibility)

    def test_high_fit_cannot_override_failed_or_unknown_eligibility(self):
        from job_watcher.config_delivery import MatchThresholds
        from job_watcher.domain.routing import route_results

        self.assertEqual(
            route_results([self.result(eligibility="failed")], MatchThresholds()), "rejected"
        )
        self.assertEqual(
            route_results([self.result(eligibility="unknown")], MatchThresholds()), "potential"
        )
        self.assertEqual(route_results([self.result()], MatchThresholds()), "chosen")

    def test_best_deliverable_profile_wins_without_hiding_unknown_opportunities(self):
        from job_watcher.config_delivery import MatchThresholds
        from job_watcher.domain.routing import best_result, route_results

        thresholds = MatchThresholds()
        values = [self.result("blocked", "0.99", "failed"), self.result("allowed", "0.85")]
        self.assertEqual(best_result(values, thresholds=thresholds)["profile_id"], "allowed")
        self.assertEqual(route_results(values, thresholds), "chosen")
        values = [self.result("low", "0.20"), self.result("unclear", "0.95", "unknown")]
        self.assertEqual(route_results(values, thresholds), "potential")
        self.assertEqual(best_result(values, thresholds=thresholds)["profile_id"], "unclear")


class SharedPolicySemanticTests(unittest.TestCase):
    def response(self, outcome="matched", evidence="Remote"):
        return dict(
            items=[
                dict(
                    id="a",
                    profiles=[
                        dict(
                            profile_id="synthetic-cpp",
                            score="0.95",
                            explanation="Synthetic assessment.",
                            category="strong"
                            if outcome == "matched"
                            else "potential"
                            if outcome == "unknown"
                            else "rejected",
                            concerns=[],
                            criteria=[
                                dict(id="r0", outcome="matched", evidence="C++"),
                                dict(id="r1", outcome=outcome, evidence=evidence),
                            ],
                        )
                    ],
                )
            ]
        )

    def test_eligibility_is_derived_from_combined_route_judgment(self):
        from job_watcher.matcher.semantic import validate_results
        from job_watcher.contracts.semantic import CodexSettings

        for outcome, evidence, expected in [
            ("matched", "Remote", "passed"),
            ("unknown", "", "unknown"),
            ("mismatched", "Remote", "failed"),
        ]:
            with self.subTest(outcome=outcome):
                good, errors = validate_results(
                    self.response(outcome, evidence),
                    [dict(id="a", text="C++ Remote")],
                    [policy_profile()],
                    CodexSettings(),
                )
                self.assertFalse(errors)
                self.assertEqual(good["a"][0].eligibility, expected)
                self.assertEqual(good["a"][0].evaluator_version, "codex-batch-v4")

    def test_unknown_or_fabricated_candidate_fact_references_are_refused(self):
        from job_watcher.matcher.semantic import validate_results
        from job_watcher.contracts.semantic import CodexSettings

        value = deepcopy(self.response())
        value["items"][0]["profiles"][0]["candidate_fact_ids"] = ["invented-fact"]
        good, errors = validate_results(
            value, [dict(id="a", text="C++ Remote")], [policy_profile()], CodexSettings()
        )
        self.assertFalse(good)
        self.assertIn("a", errors)

    def test_unknown_concern_linked_to_work_route_caps_eligibility(self):
        from job_watcher.matcher.semantic import validate_results
        from job_watcher.contracts.semantic import CodexSettings
        from job_watcher.domain.routing import route_results
        from job_watcher.config_delivery import MatchThresholds

        value = self.response()
        judgment = value["items"][0]["profiles"][0]
        judgment["category"] = "potential"
        judgment["concerns"] = [
            dict(
                kind="unknown",
                reason="Hiring eligibility is unresolved.",
                evidence="Remote",
                criterion_ids=["r1"],
            )
        ]
        good, errors = validate_results(
            value, [dict(id="a", text="C++ Remote")], [policy_profile()], CodexSettings()
        )
        self.assertFalse(errors)
        self.assertEqual(good["a"][0].eligibility, "unknown")
        self.assertEqual(route_results(good["a"], MatchThresholds()), "potential")

    def test_schema_five_roundtrip_preserves_eligibility_and_legacy_four_still_works(self):
        from uuid import uuid4
        from datetime import UTC, datetime
        from job_watcher.contracts.events import EventEnvelopeV5, decode_event, encode_event
        from job_watcher.contracts.semantic import EvaluationV5, CodexSettings
        from job_watcher.matcher.semantic import validate_results
        from tests.live_helpers import make_live_evaluation

        good, _ = validate_results(
            self.response(), [dict(id="a", text="C++ Remote")], [policy_profile()], CodexSettings()
        )
        raw = make_live_evaluation().model_dump(mode="json")
        raw["profile_results"] = [r.model_dump(mode="json") for r in good["a"]]
        event = EventEnvelopeV5(
            event_id=uuid4(),
            schema_version=5,
            occurred_at=datetime.now(UTC),
            correlation_id=uuid4(),
            payload=EvaluationV5.model_validate_json(json.dumps(raw)),
        )
        self.assertEqual(
            decode_event(encode_event(event), "vacancy.evaluated")
            .payload.profile_results[0]
            .eligibility,
            "passed",
        )


class ProfileResumeRecommendationTests(unittest.TestCase):
    def test_winning_professional_profile_suggests_its_cv_without_changing_language(self):
        from job_watcher.telegram_bot.preparation import select_template

        catalog = [
            dict(template_id="hft-en", language="en"),
            dict(template_id="cpp-en", language="en"),
        ]
        evaluation = dict(
            facts=dict(role="Senior Engineer"),
            profile_results=[
                dict(
                    profile_id="cpp", score="0.90", eligibility="passed", cv_references=["cpp-en"]
                ),
                dict(
                    profile_id="hft", score="0.98", eligibility="passed", cv_references=["hft-en"]
                ),
            ],
        )
        self.assertEqual(select_template(catalog, evaluation, "en")[0]["template_id"], "hft-en")
        self.assertIsNone(select_template(catalog, evaluation, "ru")[0])
        evaluation["profile_results"][1]["eligibility"] = "failed"
        self.assertEqual(select_template(catalog, evaluation, "en")[0]["template_id"], "cpp-en")

    def test_retired_language_reference_suggests_the_family_template_in_every_language(self):
        from job_watcher.telegram_bot.preparation import select_template

        catalog = [
            dict(template_id=t, language=lang, version=1)
            for t in ("cpp", "gamedev")
            for lang in ("en", "ru")
        ]
        evaluation = dict(
            facts=dict(role="Gameplay Engineer"),
            profile_results=[
                dict(
                    profile_id="g", score="0.9", eligibility="passed", cv_references=["gamedev-en"]
                )
            ],
        )
        for language in ("en", "ru"):
            choice = select_template(catalog, evaluation, language)[0]
            self.assertEqual((choice["template_id"], choice["language"]), ("gamedev", language))
        evaluation["profile_results"][0]["cv_references"] = ["cpp-en", "cpp-ru"]
        self.assertEqual(select_template(catalog, evaluation, "ru")[0]["template_id"], "cpp")
