"""Independent review checks semantic evidence before any PDF can be delivered."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from job_watcher.application_writer.codex import WriterCodexClient
from tests.unit.test_tailoring import make_claim, tailored_answer


def presentation_claim(claim, root):
    from job_watcher.application_writer.artifacts import ArtifactStore
    from job_watcher.application_writer.templates import TemplateRegistration, register_template
    from tests.unit.test_resume_inputs import SOURCE

    bundle = root / "presentation-bundle"
    bundle.mkdir()
    source = SOURCE.replace(
        "\\begin{itemize}\n\\item C++, Python.\n\\end{itemize}",
        r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Core:} Algorithms}",
    )
    (bundle / "main.tex").write_text(source)
    template = register_template(
        bundle,
        TemplateRegistration(
            template_id="cpp-en",
            version=1,
            owner_id="42",
            market="international",
            language="en",
        ),
        ArtifactStore(root / "objects"),
    )
    return claim.model_copy(update={"template": template})


def presentation_answer():
    answer = tailored_answer()
    answer["blocks"][-1]["entries"] = [
        {"text": "C++ concurrency", "fact_ids": ["cpp"], "emphasis": []}
    ]
    return answer


class CVValidationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.claim = make_claim(Path(self.directory.name))

    def test_review_selects_xhigh_independently_of_writer_and_has_no_tools(self):
        calls = []

        def runner(args, **kwargs):
            calls.append((args, kwargs))
            if args[1:3] == ["login", "status"]:
                return subprocess.CompletedProcess(args, 0, "Logged in using ChatGPT", "")
            output = Path(args[args.index("--output-last-message") + 1])
            output.write_text('{"findings": []}')
            return subprocess.CompletedProcess(
                args,
                0,
                json.dumps(
                    {"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 10}}
                ),
                "",
            )

        report, usage = WriterCodexClient(self.claim.options, runner=runner).review(
            self.claim, tailored_answer()
        )
        self.assertEqual(report, {"findings": []})
        self.assertEqual(usage["input_tokens"], 50)
        args, kwargs = calls[-1]
        self.assertEqual(args[args.index("--model") + 1], "gpt-6.2-sol")
        self.assertIn('model_reasoning_effort="xhigh"', args)
        self.assertIn('web_search="disabled"', args)
        self.assertIn("--ignore-user-config", args)
        self.assertEqual(kwargs["timeout"], 600)
        self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
        self.assertEqual(self.claim.options.reasoning, "low")

    def test_review_receives_confirmed_evidence_and_full_current_draft(self):
        from job_watcher.application_writer.review import build_review_prompt

        prompt = build_review_prompt(self.claim, tailored_answer())
        context = json.loads(prompt.split("\n", 1)[1])
        self.assertEqual(context["draft"], tailored_answer())
        self.assertEqual({f["status"] for f in context["facts"]}, {"confirmed"})
        self.assertEqual(context["vacancy"], self.claim.text)
        self.assertIn("Missing qualifications are gaps", prompt)

    def test_unknown_binding_or_fact_and_blank_findings_are_rejected(self):
        from job_watcher.application_writer.review import validate_review

        for update in [{"binding_id": "invented"}, {"fact_ids": ["unconfirmed"]}, {"message": " "}]:
            finding = {
                "binding_id": "summary",
                "fact_ids": ["cpp"],
                "message": "Unsupported claim.",
            }
            with self.subTest(update=update), self.assertRaises(ValueError):
                validate_review(
                    {"findings": [{**finding, **update}]}, self.claim, tailored_answer()
                )

    def test_review_fingerprint_changes_with_draft_facts_and_reviewer_settings(self):
        from job_watcher.application_writer.review import review_fingerprint

        original = review_fingerprint(self.claim, tailored_answer())
        for claim, response in [
            (self.claim, tailored_answer(changes=["Different wording"])),
            (self.claim.model_copy(update={"text": "Another vacancy"}), tailored_answer()),
            (
                self.claim.model_copy(
                    update={
                        "options": self.claim.options.model_copy(
                            update={"validation_reasoning": "high"}
                        )
                    }
                ),
                tailored_answer(),
            ),
        ]:
            with self.subTest():
                self.assertNotEqual(review_fingerprint(claim, response), original)

    def test_all_review_findings_are_forwarded_as_data_for_correction(self):
        from job_watcher.application_writer.tailoring import build_tailoring_prompt

        findings = [
            {"binding_id": "summary", "fact_ids": ["cpp"], "message": "Remove invented metric."},
            {"binding_id": None, "fact_ids": [], "message": "Restore requested emphasis."},
        ]
        prompt = build_tailoring_prompt(self.claim, review_findings=findings)
        self.assertEqual(json.loads(prompt.split("\n", 1)[1])["review_findings"], findings)
        self.assertIn("Address every review finding", prompt)

    def test_empty_model_report_cannot_clear_deterministic_presentation_findings(self):
        from job_watcher.application_writer.review import validate_review

        finding = {
            "binding_id": "skills-1",
            "fact_ids": ["cpp"],
            "message": "Remove C++ duplication from Core; it occupies the dedicated Languages row.",
        }
        with patch(
            "job_watcher.application_writer.review.presentation_findings", return_value=[finding]
        ):
            self.assertEqual(
                validate_review({"findings": []}, self.claim, tailored_answer()),
                {"findings": [finding]},
            )
            self.assertEqual(
                validate_review({"findings": [finding]}, self.claim, tailored_answer()),
                {"findings": [finding]},
            )

    def test_review_fingerprint_explicitly_versions_presentation_policy(self):
        from job_watcher.application_writer.review import review_fingerprint

        original = review_fingerprint(self.claim, tailored_answer())
        with patch("job_watcher.application_writer.review.PRESENTATION_POLICY_VERSION", "future"):
            self.assertNotEqual(review_fingerprint(self.claim, tailored_answer()), original)

    def test_review_prompt_enforces_category_occupancy_without_using_it_as_evidence(self):
        from job_watcher.application_writer.review import build_review_prompt

        prompt = build_review_prompt(self.claim, tailored_answer())
        self.assertIn("dedicated language", prompt)
        self.assertIn("Core", prompt)
        self.assertIn("not candidate facts", prompt)

    def test_ambiguous_category_duplicate_survives_empty_review_as_actionable_finding(self):
        from job_watcher.application_writer.review import validate_review

        claim = presentation_claim(self.claim, Path(self.directory.name))
        report = validate_review({"findings": []}, claim, presentation_answer())
        self.assertEqual([f["binding_id"] for f in report["findings"]], ["skills-1"])

    def test_final_gate_rejects_cached_empty_report_even_with_current_fingerprint(self):
        from job_watcher.application_writer.review import review_fingerprint
        from job_watcher.application_writer.validation_repository import assert_validated

        claim = presentation_claim(self.claim, Path(self.directory.name))
        answer = presentation_answer()
        validation = {"input_sha256": review_fingerprint(claim, answer), "report": {"findings": []}}
        with (
            patch(
                "job_watcher.application_writer.validation_repository._draft",
                return_value=(answer, validation, 0),
            ),
            self.assertRaisesRegex(ValueError, "unresolved validation"),
        ):
            assert_validated(None, claim)


class CVStyleTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.claim = make_claim(Path(self.directory.name))

    def summary(self, text):
        answer = tailored_answer()
        answer["blocks"][0]["entries"] = [{"text": text, "fact_ids": ["cpp"], "emphasis": []}]
        return answer

    def review(self, text, claim=None):
        from job_watcher.application_writer.review import validate_review

        return validate_review({"findings": []}, claim or self.claim, self.summary(text))

    def test_third_person_english_wording_survives_empty_review(self):
        findings = self.review("C++ engineer. Uses CMake for builds.")["findings"]
        self.assertEqual([f["binding_id"] for f in findings], ["summary"])
        self.assertIn('"Uses"', findings[0]["message"])

    def test_impersonal_and_first_person_english_pass(self):
        for text in (
            "Built a trading simulator. Experienced in C++ and CMake.",
            "I build low-latency C++ systems; background in networking.",
            "Background in game AI. Users of the tools benefited from faster builds.",
        ):
            self.assertEqual(self.review(text)["findings"], [], text)

    def test_russian_requires_first_person(self):
        from job_watcher.application_writer.style import style_findings
        from job_watcher.application_writer.tailoring import validate_tailoring

        def check(text):
            content = validate_tailoring(self.summary(text), self.claim)
            return style_findings(content, "ru")

        self.assertEqual(len(check("Senior разработчик. Использует C++ и CMake.")), 1)
        self.assertEqual(check("Владею C++. Разработал симулятор торговли."), [])

    def test_ai_tools_leave_summary_unless_the_vacancy_names_them(self):
        findings = self.review("C++ engineer; experienced with Claude Code and Codex.")["findings"]
        self.assertEqual(len(findings), 1)
        self.assertIn("Claude Code, Codex", findings[0]["message"])
        named = self.claim.model_copy(update={"text": "Daily work with Claude Code and Codex."})
        self.assertEqual(
            self.review("C++ engineer; experienced with Claude Code and Codex.", named)["findings"],
            [],
        )

    def test_prompts_state_voice_tool_and_terminology_rules(self):
        from job_watcher.application_writer.review import REVIEW_INSTRUCTIONS
        from job_watcher.application_writer.tailoring import build_tailoring_prompt

        prompt = build_tailoring_prompt(self.claim).split("\n", 1)[0]
        for text in (prompt, REVIEW_INSTRUCTIONS):
            self.assertIn("third person", text)
            self.assertIn("Claude Code", text)
            self.assertIn("игроки", text)

    def test_review_fingerprint_versions_style_policy(self):
        from job_watcher.application_writer.review import review_fingerprint

        original = review_fingerprint(self.claim, tailored_answer())
        with patch("job_watcher.application_writer.review.STYLE_POLICY_VERSION", "future"):
            self.assertNotEqual(review_fingerprint(self.claim, tailored_answer()), original)
