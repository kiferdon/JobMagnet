"""Interpretation resolves project evidence and cannot execute arbitrary tools."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from uuid import uuid4

from job_watcher.config_assistant import AssistantSettings
from job_watcher.telegram_bot.assistant_repository import AssistantTaskClaim


def assistant_claim(**updates):
    values = dict(
        task_id=uuid4(),
        update_id=2,
        owner_id="123456",
        token=uuid4(),
        lease_until=datetime.now(UTC) + timedelta(seconds=600),
        settings=AssistantSettings(enabled=True),
        text="Which model is answering me?",
    )
    values.update(updates)
    return AssistantTaskClaim(**values)


class AssistantInterpretationTests(unittest.TestCase):
    def test_large_history_is_bounded_without_losing_reply_context(self):
        from job_watcher.assistant.context import build_assistant_context

        class Bridge:
            def invoke(self, service, operation, payload=None):
                if operation == "snapshot":
                    return {}
                return {
                    "reply_anchor": {"job_id": "pinned"},
                    "history": [
                        {"owner_message": "x" * 5000, "result": "y" * 5000} for _ in range(12)
                    ],
                    "linked_parent": {"question": "Which location?"},
                }

        with tempfile.TemporaryDirectory() as directory:
            context = build_assistant_context(Path(directory), assistant_claim(), Bridge())
        self.assertLess(len(json.dumps(context)), 49000)
        self.assertEqual(context["conversation"]["reply_anchor"]["job_id"], "pinned")
        self.assertEqual(context["conversation"]["linked_parent"]["question"], "Which location?")

    def test_current_model_answer_uses_invocation_metadata_not_config_or_model_self_report(self):
        from job_watcher.assistant.actions import execute_assistant_plan
        from job_watcher.contracts.assistant import AssistantPlan

        claim = assistant_claim(
            settings=AssistantSettings(enabled=True, model="turn-model", reasoning="high")
        )
        context = {
            "runtime": {
                "telegram_bot": {"assistant": {"model": "new-disk-model"}},
                "matcher": {"model": "matcher-model"},
                "application_writer": {
                    "model": "writer-model",
                    "validation_model": "review-model",
                    "validation_reasoning": "xhigh",
                },
            },
            "references": {},
        }
        plan = AssistantPlan.model_validate_json(
            json.dumps(
                {
                    "actions": [{"key": "a", "kind": "runtime_status", "topic": "models"}],
                    "question": None,
                }
            )
        )
        result = execute_assistant_plan(Path("."), claim, plan, None, context=context)
        self.assertIn("turn-model", result["text"])
        self.assertIn("requested", result["text"].lower())
        self.assertIn("high", result["text"])
        self.assertNotIn("new-disk-model", result["text"])
        self.assertIn("review-model", result["text"])

    def test_unknown_profile_is_not_silently_changed_to_a_different_profile(self):
        from job_watcher.assistant.actions import execute_assistant_plan
        from job_watcher.contracts.assistant import AssistantPlan

        plan = AssistantPlan.model_validate_json(
            json.dumps(
                {
                    "actions": [
                        {
                            "key": "a",
                            "kind": "query_matches",
                            "profile": "missing",
                            "limit": 5,
                            "query": "",
                            "sort": "newest",
                            "min_score": None,
                        }
                    ],
                    "question": None,
                }
            )
        )
        result = execute_assistant_plan(
            Path("."),
            assistant_claim(),
            plan,
            None,
            context={
                "runtime": {"matcher": {"profiles": [{"id": "cpp", "name": "C++"}]}},
                "references": {},
            },
        )
        self.assertEqual(result["state"], "partially_failed")
        self.assertIn("missing", result["text"])

    def test_query_returns_real_records_and_describes_a_text_filter(self):
        from job_watcher.assistant.actions import execute_assistant_plan
        from job_watcher.contracts.assistant import AssistantPlan

        class Bridge:
            def invoke(self, service, operation, payload):
                if (service, operation) != ("matcher", "query_matches"):
                    raise AssertionError("unexpected operation")
                return {
                    "items": [
                        {
                            "id": str(number),
                            "url": f"https://example.test/{number}",
                            "title": f"HFT role {number}",
                            "score": "0.9",
                            "received_at": "2026-10-30T00:00:00Z",
                        }
                        for number in [3, 2, 1]
                    ],
                    "filter": "Text filter: HFT",
                }

        plan = AssistantPlan.model_validate_json(
            json.dumps(
                {
                    "actions": [
                        {
                            "key": "a",
                            "kind": "query_matches",
                            "profile": None,
                            "limit": 5,
                            "query": "HFT",
                            "sort": "newest",
                            "min_score": None,
                        }
                    ],
                    "question": None,
                }
            )
        )
        result = execute_assistant_plan(
            Path("."), assistant_claim(), plan, Bridge(), context={"runtime": {}, "references": {}}
        )
        self.assertEqual(result["state"], "applied")
        self.assertIn("3 matches", result["text"])
        self.assertIn("Text filter: HFT", result["text"])
        self.assertIn("https://example.test/1", result["text"])

    def test_subscription_interpreter_uses_its_pinned_model_schema_and_no_tools(self):
        from job_watcher.assistant.codex import AssistantCodexClient

        calls = []

        def runner(args, **kwargs):
            calls.append((args, kwargs))
            if args[1:3] == ["login", "status"]:
                return subprocess.CompletedProcess(args, 0, "Logged in using ChatGPT", "")
            Path(args[args.index("--output-last-message") + 1]).write_text(
                json.dumps(
                    {
                        "actions": [{"kind": "runtime_status", "key": "a", "topic": "models"}],
                        "question": None,
                    }
                )
            )
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps(
                    {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}
                ),
                "",
            )

        claim = assistant_claim()
        plan, usage = AssistantCodexClient(claim.settings, runner=runner).interpret(
            claim, {"runtime": {}, "references": {}}
        )
        self.assertEqual(plan.actions[0].topic, "models")
        self.assertEqual(usage["output_tokens"], 5)
        self.assertIn("--ignore-user-config", calls[-1][0])
        self.assertIn('web_search="disabled"', calls[-1][0])
        self.assertNotIn("OPENAI_API_KEY", calls[-1][1]["env"])

    def test_unsupported_development_is_recorded_without_deploy(self):
        from job_watcher.assistant.actions import execute_assistant_plan
        from job_watcher.contracts.assistant import AssistantPlan

        plan = AssistantPlan.model_validate_json(
            json.dumps(
                {
                    "actions": [
                        {
                            "kind": "record_task_brief",
                            "key": "a",
                            "title": "New adapter",
                            "description": "Support an unsupported API",
                        }
                    ],
                    "question": None,
                }
            )
        )
        result = execute_assistant_plan(
            Path("."), assistant_claim(), plan, None, context={"runtime": {}, "references": {}}
        )
        self.assertIn("brief", result["text"].lower())
        self.assertNotIn("reply_markup", result)

    def test_document_index_reads_only_allowlisted_repository_text(self):
        from job_watcher.assistant.context import repository_evidence

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "docs").mkdir()
            (root / "private").mkdir()
            (root / "docs" / "guide.md").write_text(
                "CV validation uses independent model settings."
            )
            (root / "private" / "secret.md").write_text(
                "CV validation synthetic private credential"
            )
            (root / "docs" / "escape.md").symlink_to(root / "private" / "secret.md")
            refs = repository_evidence(root, "CV validation")
            self.assertTrue(refs)
            self.assertNotIn("synthetic private credential", json.dumps(refs))

    def test_provider_schema_has_no_lookaround_or_untyped_operands(self):
        from job_watcher.assistant.codex import assistant_schema

        schema = assistant_schema()
        self.assertNotIn("(?=", json.dumps(schema))
        criteria = [v for v in schema["$defs"].values() if "operator" in v.get("properties", {})]
        self.assertTrue(criteria)
        for criterion in criteria:
            self.assertIn("const", criterion["properties"]["operator"])
            self.assertTrue(set(criterion["properties"]["operand"]) & {"type", "$ref", "anyOf"})

    def test_provider_schema_uses_only_strict_compatible_objects(self):
        from job_watcher.assistant.codex import assistant_schema

        unsupported = {"maxProperties", "minProperties", "propertyNames", "patternProperties"}

        def visit(value, path):
            if isinstance(value, dict):
                self.assertFalse(unsupported & set(value), path)
                if value.get("type") == "object":
                    self.assertIs(value.get("additionalProperties"), False, path)
                    self.assertEqual(set(value["required"]), set(value["properties"]), path)
                for key, child in value.items():
                    visit(child, f"{path}/{key}")
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    visit(child, f"{path}[{index}]")

        visit(assistant_schema(), "")

    def test_model_compensation_equivalent_pairs_become_a_currency_map(self):
        from job_watcher.contracts.assistant import PolicyAction

        operand = {
            "amount": "3000",
            "currency": "EUR",
            "period": "month",
            "basis": "gross",
            "equivalents": [{"currency": "RUB", "amount": "270000"}],
        }
        action = PolicyAction.model_validate(
            {
                "key": "pay",
                "kind": "propose_search_policy",
                "work_options": {"allowed_countries": ["DE"]},
                "required": [{"field": "compensation", "operator": "at_least", "operand": operand}],
            }
        )
        saved = action.model_dump(mode="json")
        self.assertEqual(saved["required"][0]["operand"]["equivalents"], {"RUB": "270000"})
        self.assertEqual(PolicyAction.model_validate(saved), action)
        duplicate = dict(operand, equivalents=operand["equivalents"] * 2)
        with self.assertRaises(ValueError):
            PolicyAction.model_validate(
                dict(saved, required=[dict(saved["required"][0], operand=duplicate)])
            )

    def test_model_answer_distinguishes_configured_and_loaded_runtime(self):
        from job_watcher.assistant.actions import _runtime_answer

        context = {
            "runtime": {
                "matcher": {
                    "model": "saved-new",
                    "reasoning": "low",
                    "loaded_models": {"model": "running-old", "reasoning": "high"},
                },
                "application_writer": {},
            }
        }
        text = _runtime_answer(assistant_claim(), "models", context)
        self.assertIn("saved-new", text)
        self.assertIn("running-old", text)
        self.assertIn("configured", text.lower())
        self.assertIn("loaded", text.lower())

    def test_profile_schema_constrains_skill_operator_and_operand(self):
        from job_watcher.assistant.codex import assistant_schema

        schema = assistant_schema()
        skills = next(
            v
            for v in schema["$defs"].values()
            if v.get("properties", {}).get("field", {}).get("const") == "skills"
        )
        self.assertEqual(skills["properties"]["operator"]["const"], "all_of")
        self.assertEqual(skills["properties"]["operand"]["type"], "array")
