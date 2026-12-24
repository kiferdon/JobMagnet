from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from job_watcher.contracts.live import LiveProfile
from tests.live_helpers import live_profile_data


def profiles():
    return [LiveProfile.model_validate_json(json.dumps(live_profile_data()))]


def options(**changes):
    from job_watcher.contracts.semantic import CodexSettings

    return CodexSettings(**changes)


def item(key="a", text="Build C++ systems remotely."):
    return dict(id=key, text=text)


def answer(key="a", **changes):
    value = dict(
        id=key,
        profiles=[
            dict(
                profile_id="synthetic-cpp",
                score="0.90",
                explanation="Strong C++ systems fit.",
                category="strong",
                concerns=[],
                criteria=[dict(id="r0", outcome="matched", evidence="C++")],
            )
        ],
    )
    value.update(changes)
    return value


class BatchReadinessTests(unittest.TestCase):
    def test_explicit_and_prompt_full_work_does_not_wait_for_item_count(self):
        from job_watcher.matcher.semantic_repository import _batch_waits

        now = datetime.now(UTC)
        ready = ("1", "C++ programmer", now, 0, [], True)
        ordinary = ("2", "C++ programmer", now, 0, [], False)
        config = options(flush_seconds=600, max_input_characters=1200)
        self.assertFalse(_batch_waits([ready], profiles(), config, now))
        with patch("job_watcher.matcher.semantic_repository.build_prompt", return_value="x" * 1300):
            self.assertFalse(_batch_waits([ordinary], profiles(), config, now))
        with patch("job_watcher.matcher.semantic_repository.build_prompt", return_value="x" * 1100):
            self.assertTrue(_batch_waits([ordinary], profiles(), config, now))


class SemanticTests(unittest.TestCase):
    def test_defaults_enforce_five_items_and_ten_minute_flush(self):
        config = options()
        self.assertEqual((config.batch_size, config.flush_seconds), (5, 600))
        for changes in [dict(batch_size=6), dict(flush_seconds=901), dict(timeout_seconds=0)]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                options(**changes)

    def test_profile_and_settings_changes_invalidate_cache_but_whitespace_does_not(self):
        from job_watcher.matcher.semantic import semantic_key

        base = semantic_key("C++ job\n", profiles(), options())
        self.assertEqual(base, semantic_key("C++ job  \n\n", profiles(), options()))
        self.assertNotEqual(base, semantic_key("Java job", profiles(), options()))
        self.assertNotEqual(base, semantic_key("C++ job", profiles(), options(reasoning="medium")))
        changed = [profiles()[0].model_copy(update={"version": 2})]
        self.assertNotEqual(base, semantic_key("C++ job", changed, options()))

    def test_prompt_shares_profile_once_and_preserves_requirements(self):
        from job_watcher.matcher.semantic import build_prompt

        prompt = build_prompt(
            [item("a"), item("b", "No visa sponsorship; remote only in EEA.")], profiles()
        )
        self.assertEqual(prompt.count('"profile_id":"synthetic-cpp"'), 1)
        self.assertIn("No visa sponsorship; remote only in EEA.", prompt)
        self.assertNotIn("reviewed", prompt)
        self.assertNotIn("declared_fields", prompt)

    def test_partial_invalid_neighbors_do_not_discard_valid_results(self):
        from job_watcher.matcher.semantic import validate_results

        good, errors = validate_results(
            {"items": [answer(), answer("b", profiles=[])]},
            [item(), item("b")],
            profiles(),
            options(),
        )
        self.assertEqual(set(good), {"a"})
        self.assertEqual(set(errors), {"b"})
        self.assertEqual(str(good["a"][0].score), "0.90")
        self.assertEqual(good["a"][0].category, "strong")

    def test_fabricated_evidence_and_duplicate_ids_are_rejected(self):
        from job_watcher.matcher.semantic import validate_results

        bad = answer()
        bad["profiles"][0]["criteria"][0]["evidence"] = "invented"
        good, errors = validate_results({"items": [bad]}, [item()], profiles(), options())
        self.assertFalse(good)
        self.assertIn("a", errors)
        good, errors = validate_results(
            {"items": [answer(), answer()]}, [item()], profiles(), options()
        )
        self.assertFalse(good)
        self.assertIn("a", errors)

    def test_rejections_record_a_fixed_reason_without_model_or_vacancy_text(self):
        from job_watcher.matcher.semantic import rejection_reason, validate_results

        bad = answer()
        bad["profiles"][0]["criteria"][0]["evidence"] = "invented secret quote"
        cases = [
            ({"items": [bad]}, "unverified_semantic_evidence"),
            ({"items": [answer(), answer()]}, "missing_or_duplicated_semantic_item"),
            ({"items": [answer(profiles=[{**answer()["profiles"][0], "score": "x"}])]}, None),
        ]
        for response, expected in cases:
            with self.subTest(expected=expected):
                details = {}
                good, errors = validate_results(response, [item()], profiles(), options(), details)
                self.assertFalse(good)
                self.assertEqual(errors, {"a": "codex_invalid_result"})
                self.assertRegex(details["a"], r"^[a-z][a-z0-9_]{0,99}$")
                if expected:
                    self.assertEqual(details["a"], expected)
                self.assertNotIn("secret", details["a"])
        self.assertEqual(rejection_reason(ValueError("free text: 'secret'")), "valueerror")
        self.assertEqual(rejection_reason(KeyError("secret")), "keyerror")

    def test_unknown_has_separate_coverage_and_cannot_be_strong(self):
        from job_watcher.matcher.semantic import validate_results

        value = answer()
        value["profiles"][0]["criteria"][0].update(outcome="unknown", evidence="")
        good, _ = validate_results({"items": [value]}, [item()], profiles(), options())
        result = good["a"][0]
        self.assertEqual((result.category, str(result.coverage)), ("potential", "0.00"))

    def test_v4_event_preserves_semantic_explanation(self):
        from uuid import uuid4
        from job_watcher.contracts.events import EventEnvelopeV4, decode_event, encode_event
        from job_watcher.contracts.semantic import EvaluationV4
        from job_watcher.matcher.semantic import validate_results
        from tests.live_helpers import make_live_evaluation

        good, _ = validate_results({"items": [answer()]}, [item()], profiles(), options())
        base = make_live_evaluation().model_dump(mode="json")
        base["profile_results"] = [r.model_dump(mode="json") for r in good["a"]]
        evaluation = EvaluationV4.model_validate_json(json.dumps(base))
        event = EventEnvelopeV4(
            event_id=uuid4(),
            schema_version=4,
            occurred_at=datetime.now(UTC),
            correlation_id=uuid4(),
            payload=evaluation,
        )
        restored = decode_event(encode_event(event), "vacancy.evaluated")
        self.assertEqual(restored.payload.profile_results[0].explanation, "Strong C++ systems fit.")

    def test_runner_refuses_api_auth_without_a_model_call(self):
        from job_watcher.matcher.codex import CodexClient, CodexError

        with patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, "Logged in using an API key", ""),
        ) as run:
            with self.assertRaises(CodexError) as error:
                CodexClient(options()).evaluate([item()], profiles())
            self.assertEqual(error.exception.code, "codex_chatgpt_login_required")
            self.assertEqual(run.call_count, 1)

    def test_runner_uses_separate_limits_and_refuses_oversize_before_codex(self):
        from job_watcher.matcher.codex import CodexClient, CodexError
        from job_watcher.matcher.semantic import build_prompt

        single = [item(text="C++ role. " + "Long requirements. " * 120)]
        cap = len(build_prompt(single, profiles()))
        client = CodexClient(options(max_input_characters=cap - 1, max_single_input_characters=cap))
        with patch.object(client, "_run") as run:
            client.evaluate(single, profiles())
            self.assertEqual(len(run.call_args.args[0]), cap)
            self.assertEqual(run.call_args.kwargs["input_limit"], cap)
            client.evaluate([item(), item("b")], profiles())
            self.assertEqual(run.call_args.kwargs["input_limit"], cap - 1)

        with patch("subprocess.run") as run, self.assertRaises(CodexError) as error:
            client.evaluate([item(text=single[0]["text"] + " more requirements")], profiles())
        self.assertEqual(error.exception.code, "codex_input_too_large")
        run.assert_not_called()

    def test_runner_uses_stdin_isolated_context_and_records_usage(self):
        from job_watcher.matcher.codex import CodexClient

        calls = []

        def run(args, **kwargs):
            calls.append((args, kwargs))
            if args[1:3] == ["login", "status"]:
                return subprocess.CompletedProcess(args, 0, "Logged in using ChatGPT", "")
            output = Path(args[args.index("--output-last-message") + 1])
            output.write_text(json.dumps({"items": [answer()]}))
            events = [
                dict(
                    type="turn.completed",
                    usage=dict(input_tokens=100, cached_input_tokens=30, output_tokens=20),
                )
            ]
            return subprocess.CompletedProcess(args, 0, "\n".join(map(json.dumps, events)), "")

        with patch("subprocess.run", side_effect=run):
            response, usage = CodexClient(options()).evaluate([item()], profiles())
        args, kwargs = calls[-1]
        self.assertIn("--ephemeral", args)
        self.assertIn("--ignore-user-config", args)
        self.assertTrue(any(arg.startswith("model_instructions_file=") for arg in args))
        self.assertNotIn("Build C++", " ".join(args))
        self.assertIn("Build C++", kwargs["input"])
        self.assertNotIn("JobMagnique", str(kwargs["cwd"]))
        self.assertEqual(usage["input_tokens"], 100)
        self.assertEqual(response["items"][0]["id"], "a")

    def test_codex_configuration_rejects_unreviewed_profiles(self):
        from job_watcher.config_live import LiveConfig
        from tests.live_helpers import live_config_data, live_profile_data

        with self.assertRaises(ValueError):
            LiveConfig.model_validate_json(
                json.dumps(
                    live_config_data(
                        codex={"enabled": True}, profiles=[live_profile_data(reviewed=False)]
                    )
                )
            )

    def test_unknown_salary_is_not_automatically_exempt(self):
        from job_watcher.matcher.semantic import validate_results
        from tests.live_helpers import live_profile_data

        p = LiveProfile.model_validate_json(
            json.dumps(
                live_profile_data(
                    required=[
                        dict(
                            field="compensation",
                            operator="at_least",
                            when_unknown="allow_absent",
                            operand=dict(
                                amount="100", currency="USD", period="month", basis="gross"
                            ),
                        )
                    ]
                )
            )
        )
        value = answer()
        value["profiles"][0]["criteria"][0].update(outcome="unknown", evidence="")
        good, _ = validate_results({"items": [value]}, [item()], [p], options())
        self.assertEqual(good["a"][0].category, "potential")
        value["profiles"][0]["criteria"][0]["outcome"] = "exempt"
        good, _ = validate_results({"items": [value]}, [item()], [p], options())
        self.assertEqual(good["a"][0].category, "strong")

    def test_overall_route_blocker_is_not_lost_when_individual_fields_match(self):
        from job_watcher.matcher.semantic import validate_results

        value = answer()
        value["profiles"][0].update(
            category="rejected",
            concerns=[
                dict(
                    kind="blocker",
                    reason="Remote EEA option and Dubai office option cannot be combined.",
                    evidence="Remote EEA or Dubai office",
                )
            ],
        )
        good, _ = validate_results(
            {"items": [value]},
            [item(text="C++ engineering. Remote EEA or Dubai office")],
            profiles(),
            options(),
        )
        self.assertEqual(good["a"][0].category, "rejected")
        self.assertTrue(any("cannot be combined" in reason for reason in good["a"][0].violated))

    def test_additional_unverified_requirement_keeps_overall_result_potential(self):
        from job_watcher.matcher.semantic import validate_results

        value = answer()
        value["profiles"][0].update(
            category="potential",
            concerns=[
                dict(
                    kind="unknown",
                    reason="Mandatory HFT experience is not established by the search profile.",
                    evidence="",
                )
            ],
        )
        good, _ = validate_results({"items": [value]}, [item()], profiles(), options())
        self.assertEqual(good["a"][0].category, "potential")

    def test_missing_codex_executable_is_a_safe_actionable_failure(self):
        from job_watcher.matcher.codex import CodexClient, CodexError

        with patch("subprocess.run", side_effect=FileNotFoundError("sensitive path")):
            with self.assertRaises(CodexError) as failure:
                CodexClient(options()).evaluate([item()], profiles())
        self.assertEqual(failure.exception.code, "codex_unavailable")
