import unittest
from unittest.mock import patch

from job_watcher.contracts.live import LiveProfile
from job_watcher.contracts.semantic import CodexSettings
from tests.unit.test_semantic import answer, profiles as base_profiles


def profile():
    return base_profiles()[0]


class CombinedScreeningTests(unittest.TestCase):
    def test_concerns_cannot_use_another_profiles_shared_criterion(self):
        from job_watcher.matcher.screening import validate_combined_results

        other = profile().model_dump(mode="json")
        other.update(
            id="python", required=[{"field": "skills", "operator": "all_of", "operand": ["Python"]}]
        )
        profiles = [profile(), LiveProfile.model_validate(other)]
        raw = answer("one")
        first = raw["profiles"][0]
        raw.update(
            kind="evaluated",
            shared_criteria=[
                {"id": "c0", "outcome": "matched", "evidence": "C++"},
                {"id": "c1", "outcome": "matched", "evidence": "Python"},
            ],
        )
        raw["profiles"] = [
            {
                **first,
                "criteria": [],
                "concerns": [
                    {
                        "kind": "unknown",
                        "reason": "Review",
                        "evidence": "Python",
                        "criterion_ids": ["c1"],
                    }
                ],
            },
            {**first, "profile_id": "python", "criteria": []},
        ]
        details = {}
        good, bad = validate_combined_results(
            {"items": [raw]},
            [{"id": "one", "text": "C++ and Python"}],
            profiles,
            CodexSettings(),
            details,
        )
        self.assertFalse(good)
        self.assertIn("one", bad)
        self.assertEqual(details, {"one": "unknown_or_cross_profile_concern_criterion"})

    def test_shared_concern_references_preserve_work_route_authority(self):
        from job_watcher.matcher.screening import validate_combined_results
        from tests.unit.test_search_policy import policy_profile

        items = [{"id": "one", "text": "C++ role; EU only."}]
        for outcome, kind, eligibility in [
            ("mismatched", "blocker", "failed"),
            ("unknown", "unknown", "unknown"),
            ("matched", "unknown", "unknown"),
            ("matched", "blocker", None),
        ]:
            with self.subTest(outcome=outcome):
                raw = answer("one")
                raw.update(
                    kind="evaluated",
                    shared_criteria=[
                        {"id": "c0", "outcome": "matched", "evidence": "C++"},
                        {
                            "id": "c1",
                            "outcome": outcome,
                            "evidence": "" if outcome == "unknown" else "EU only",
                        },
                    ],
                )
                raw["profiles"][0].update(
                    criteria=[],
                    category="rejected" if kind == "blocker" else "potential",
                    concerns=[
                        {
                            "kind": kind,
                            "reason": "Work route needs review",
                            "evidence": "EU only",
                            "criterion_ids": ["c1"],
                            "feedback_rule_ids": [],
                        }
                    ],
                )
                good, bad = validate_combined_results(
                    {"items": [raw]}, items, [policy_profile()], CodexSettings()
                )
                if eligibility is None:
                    self.assertFalse(good)
                    self.assertIn("one", bad)
                else:
                    self.assertFalse(bad)
                    self.assertEqual(good["one"][0].eligibility, eligibility)

    def test_screen_out_requires_exact_source_evidence_and_covers_every_profile(self):
        from job_watcher.matcher.screening import validate_combined_results

        items = [{"id": "one", "text": "Administrative notice: scheduled maintenance."}]
        raw = {
            "id": "one",
            "kind": "screened_out",
            "reason": "not_a_vacancy",
            "evidence": "Administrative notice: scheduled maintenance.",
            "profile_ids": ["synthetic-cpp"],
        }
        good, bad = validate_combined_results({"items": [raw]}, items, [profile()], CodexSettings())
        self.assertFalse(bad)
        self.assertEqual(good["one"].reason, "not_a_vacancy")
        for changes in [
            {"evidence": "invented"},
            {"evidence": ""},
            {"profile_ids": []},
            {"reason": "missing_cpp"},
        ]:
            good, bad = validate_combined_results(
                {"items": [{**raw, **changes}]}, items, [profile()], CodexSettings()
            )
            self.assertFalse(good)
            self.assertEqual(bad, {"one": "codex_invalid_result"})

    def test_legacy_full_evaluation_still_validates(self):
        from job_watcher.matcher.screening import validate_combined_results

        good, bad = validate_combined_results(
            {"items": [answer("one")]},
            [{"id": "one", "text": "Build C++ systems remotely."}],
            [profile()],
            CodexSettings(),
        )
        self.assertFalse(bad)
        self.assertEqual(good["one"][0].profile_id, "synthetic-cpp")

    def test_compact_prompt_interns_identical_criteria_and_expands_validated_judgments(self):
        from job_watcher.matcher.screening import compact_input, validate_combined_results

        profiles = [profile(), profile().model_copy(update={"id": "engine", "name": "Engine"})]
        items = [{"id": "one", "text": "Build C++ systems remotely."}]
        data = compact_input(items, profiles)
        self.assertEqual(len(data["criterion_catalog"]), 1)
        self.assertEqual(data["profiles"][0]["criteria"], data["profiles"][1]["criteria"])
        raw = answer("one")
        first = raw["profiles"][0]
        raw.update(
            kind="evaluated",
            shared_criteria=[{"id": "c0", "outcome": "matched", "evidence": "C++"}],
        )
        raw["profiles"] = [
            {**first, "criteria": []},
            {**first, "profile_id": "engine", "criteria": []},
        ]
        good, bad = validate_combined_results({"items": [raw]}, items, profiles, CodexSettings())
        self.assertFalse(bad)
        self.assertEqual(len(good["one"]), 2)
        self.assertEqual(good["one"][1].breakdown[0].outcome, "matched")

    def test_scoped_feedback_prevents_sharing_judgments(self):
        from job_watcher.matcher.screening import compact_input

        profiles = [profile(), profile().model_copy(update={"id": "engine", "name": "Engine"})]
        items = [
            {
                "id": "one",
                "text": "C++",
                "feedback_rules": [
                    {
                        "rule_id": "only_engine",
                        "profile_ids": ["engine"],
                        "mode": "hard",
                        "condition": "Exclude unpaid work",
                    }
                ],
            }
        ]
        data = compact_input(items, profiles)
        self.assertEqual(len(data["criterion_catalog"]), 2)

    def test_compact_prompt_saves_bytes_for_profiles_with_large_shared_policy(self):
        from job_watcher.matcher.screening import build_compact_prompt
        from job_watcher.matcher.semantic import build_legacy_prompt

        base = profile().model_dump(mode="json")
        base["required"] += [
            {
                "field": "skills",
                "operator": "all_of",
                "operand": ["a_shared_technology_" + str(n) for n in range(60)],
            }
        ]
        profiles = [LiveProfile.model_validate({**base, "id": "p" + str(i)}) for i in range(3)]
        items = [{"id": "one", "text": "C++ engineer"}]
        self.assertLess(
            len(build_compact_prompt(items, profiles).encode()),
            len(build_legacy_prompt(items, profiles).encode()),
        )

    def test_schema_has_distinct_screening_and_full_evaluation_variants(self):
        from job_watcher.matcher.screening import combined_output_schema

        schema = combined_output_schema()
        variants = schema["properties"]["items"]["items"]["anyOf"]
        self.assertEqual(len(variants), 2)
        self.assertIn("profile_ids", variants[0]["properties"])
        self.assertIn("shared_criteria", variants[1]["properties"])

    def test_batch_schema_requires_every_item_and_every_profile_exactly(self):
        from job_watcher.contracts.json_schema import strict_output_schema
        from job_watcher.matcher.screening import combined_output_schema

        schema = strict_output_schema(combined_output_schema(["one", "two"], ["cpp", "ai"]))
        items = schema["properties"]["items"]
        self.assertEqual((items["minItems"], items["maxItems"]), (2, 2))
        screening, evaluated = items["items"]["anyOf"]
        for variant in (screening, evaluated):
            self.assertEqual(variant["properties"]["id"]["enum"], ["one", "two"])
        profiles = evaluated["properties"]["profiles"]
        # An evaluated item can no longer be a schema-valid `profiles: []`.
        self.assertEqual((profiles["minItems"], profiles["maxItems"]), (2, 2))
        self.assertEqual(profiles["items"]["properties"]["profile_id"]["enum"], ["cpp", "ai"])
        # Without criterion refs, judgments keep the open shared/local split.
        self.assertNotIn("minItems", evaluated["properties"]["shared_criteria"])
        listed = screening["properties"]["profile_ids"]
        self.assertEqual((listed["minItems"], listed["maxItems"]), (2, 2))
        self.assertEqual(listed["items"]["enum"], ["cpp", "ai"])

    def test_batch_schema_requires_a_judgment_for_every_catalog_criterion(self):
        from job_watcher.matcher.screening import (
            batch_criterion_refs,
            combined_output_schema,
            validate_combined_results,
        )

        other = profile().model_dump(mode="json")
        other.update(
            id="python", required=[{"field": "skills", "operator": "all_of", "operand": ["Python"]}]
        )
        profiles = [profile(), LiveProfile.model_validate(other)]
        items = [{"id": "one", "text": "Build C++ systems remotely."}]
        refs = batch_criterion_refs(items, profiles)
        self.assertGreater(len(refs), 1)
        schema = combined_output_schema(["one"], [p.id for p in profiles], refs)
        evaluated = schema["properties"]["items"]["items"]["anyOf"][1]
        shared = evaluated["properties"]["shared_criteria"]
        self.assertEqual((shared["minItems"], shared["maxItems"]), (len(refs), len(refs)))
        self.assertEqual(shared["items"]["properties"]["id"]["enum"], refs)
        criteria = evaluated["properties"]["profiles"]["items"]["properties"]["criteria"]
        self.assertEqual(criteria["maxItems"], 0)
        # An answer of that shape passes the unchanged validator.
        base = answer("one")["profiles"][0]
        raw = {
            "id": "one",
            "kind": "evaluated",
            "shared_criteria": [
                {"id": ref, "outcome": "matched", "evidence": "C++"} for ref in refs
            ],
            "profiles": [{**base, "profile_id": p.id, "criteria": []} for p in profiles],
        }
        good, bad = validate_combined_results({"items": [raw]}, items, profiles, CodexSettings())
        self.assertFalse(bad)
        self.assertEqual(set(good), {"one"})

    def test_client_pins_the_schema_to_the_claimed_batch(self):
        from job_watcher.matcher.codex import CodexClient

        seen = {}

        def run(_client, prompt, schema, *, input_limit):
            seen["schema"] = schema
            seen["input_limit"] = input_limit
            return {}, {}

        with patch.object(CodexClient, "_run", run):
            CodexClient(CodexSettings()).evaluate(
                [{"id": "one", "text": "C++"}, {"id": "two", "text": "C++"}], [profile()]
            )
        self.assertEqual(seen["input_limit"], CodexSettings().max_input_characters)
        items = seen["schema"]["properties"]["items"]
        self.assertEqual(items["minItems"], 2)
        evaluated = items["items"]["anyOf"][1]["properties"]
        profiles = evaluated["profiles"]
        self.assertEqual(profiles["items"]["properties"]["profile_id"]["enum"], [profile().id])
        self.assertIn("minItems", evaluated["shared_criteria"])

    def test_manual_full_evaluation_request_cannot_be_screened_out(self):
        from job_watcher.matcher.screening import validate_combined_results

        items = [{"id": "one", "text": "Administrative notice", "force_evaluation": True}]
        raw = {
            "id": "one",
            "kind": "screened_out",
            "reason": "not_a_vacancy",
            "evidence": "Administrative notice",
            "profile_ids": ["synthetic-cpp"],
        }
        good, bad = validate_combined_results({"items": [raw]}, items, [profile()], CodexSettings())
        self.assertFalse(good)
        self.assertIn("one", bad)

    def test_display_title_and_employer_are_kept_only_as_exact_source_quotes(self):
        from job_watcher.matcher.screening import validate_combined_results

        text = "Senior C++ Developer (HFT)\nIntella\nBuild C++ systems remotely."
        cases = [
            ({"role": "Senior C++ Developer (HFT)", "company": "Intella"}, None),
            ({"role": " Senior C++ Developer (HFT) ", "company": None}, None),
            ({"role": "Senior C++ Engineer", "company": "Confidential"}, None),
            ({"role": "Developer (HFT)\nIntella", "company": "Hidden"}, None),
            (None, None),
        ]
        expected = [
            {"role": "Senior C++ Developer (HFT)", "company": "Intella"},
            {"role": "Senior C++ Developer (HFT)"},
            None,
            None,
            None,
        ]
        for (display, _), wanted in zip(cases, expected):
            with self.subTest(display=display):
                raw = {**answer("one"), "kind": "evaluated", "display": display}
                displays = {}
                good, bad = validate_combined_results(
                    {"items": [raw]},
                    [{"id": "one", "text": text}],
                    [profile()],
                    CodexSettings(),
                    None,
                    displays,
                )
                # A bad display never rejects the assessment itself.
                self.assertFalse(bad)
                self.assertIn("one", good)
                self.assertEqual(displays.get("one"), wanted)

    def test_schema_requires_a_nullable_display_for_evaluated_items(self):
        from job_watcher.matcher.screening import build_compact_prompt, combined_output_schema

        evaluated = combined_output_schema()["properties"]["items"]["items"]["anyOf"][1]
        display = evaluated["properties"]["display"]
        self.assertIn("display", evaluated["required"])
        self.assertEqual(display["required"], ["role", "company"])
        self.assertFalse(display["additionalProperties"])
        self.assertIn({"type": "null"}, display["properties"]["company"]["anyOf"])
        self.assertIn("display:{role,company}", build_compact_prompt([], [profile()]))
