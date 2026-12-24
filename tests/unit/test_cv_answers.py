from datetime import UTC, datetime
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4
from tests.unit.test_tailoring import make_claim


class CvAnswerTests(unittest.TestCase):
    def test_owner_answer_is_confirmed_scoped_evidence_without_editing_inventory(self):
        from job_watcher.contracts.applications import OwnerAnswer
        from job_watcher.application_writer.answers import incorporate_answers

        with tempfile.TemporaryDirectory() as directory:
            claim = make_claim(Path(directory))
            answer = OwnerAnswer(
                answer_id=uuid4(),
                question_job_id=claim.request.job_id,
                questions=["What did you do at Example?"],
                text="At Example I optimized the parser with C++.",
                recorded_at=datetime.now(UTC),
                confirmed=True,
            )
            request = claim.request.model_copy(update={"owner_answers": [answer]})
            merged = incorporate_answers(claim.experience, claim.template, request)
            self.assertNotEqual(merged.sha256, claim.experience.sha256)
            self.assertEqual(len(claim.experience.facts) + 1, len(merged.facts))
            added = merged.facts[-1]
            self.assertEqual(added.status, "confirmed")
            self.assertEqual(added.scope_id, claim.template.experience_entries[0].scope_id)
            self.assertIn(answer.answer_id.hex, added.sources[0])
            self.assertEqual(
                len(incorporate_answers(merged, claim.template, request).facts), len(merged.facts)
            )

    def test_unspecified_employer_is_not_assigned_to_a_role(self):
        from job_watcher.contracts.applications import OwnerAnswer
        from job_watcher.application_writer.answers import incorporate_answers

        with tempfile.TemporaryDirectory() as directory:
            claim = make_claim(Path(directory))
            answer = OwnerAnswer(
                answer_id=uuid4(),
                question_job_id=claim.request.job_id,
                questions=["Which skills can you confirm?"],
                text="I use C++20 and Python.",
                recorded_at=datetime.now(UTC),
                confirmed=True,
            )
            merged = incorporate_answers(
                claim.experience,
                claim.template,
                claim.request.model_copy(update={"owner_answers": [answer]}),
            )
            self.assertIsNone(merged.facts[-1].scope_id)

    def test_owner_instruction_is_confirmed_evidence_scoped_to_named_employer(self):
        from job_watcher.application_writer.answers import incorporate_instructions

        with tempfile.TemporaryDirectory() as directory:
            claim = make_claim(Path(directory))
            request = claim.request.model_copy(
                update={"instructions": "Add AI workflow setup and TDD to my Example role."}
            )
            merged = incorporate_instructions(claim.experience, claim.template, request)
            added = merged.facts[-1]
            self.assertEqual(added.fact_id, "instruction-" + request.job_id.hex)
            self.assertEqual(added.status, "confirmed")
            self.assertEqual(added.scope_id, claim.template.experience_entries[0].scope_id)
            self.assertIn(added, merged.confirmed_facts)
            self.assertNotEqual(merged.sha256, claim.experience.sha256)
            again = incorporate_instructions(merged, claim.template, request)
            self.assertEqual(again.facts, merged.facts)

    def test_styled_employer_heading_still_scopes_owner_text(self):
        from types import SimpleNamespace
        from job_watcher.application_writer.answers import _scope
        from job_watcher.application_writer.experience_layout import experience_entry_spans
        from tests.unit.test_resume_inputs import SOURCE

        source = SOURCE.replace(
            "{Example}",
            r"{{\color{blue}\href{https://example.test/}{(Example Labs, a Group Company)}}}",
        )
        entries = experience_entry_spans(source)
        scopes = [entry.scope_id for entry in entries]
        self.assertEqual(scopes, ["role:example-labs-a-group-company-2023"])
        template = SimpleNamespace(source=source, experience_entries=entries)
        self.assertEqual(_scope("Add TDD to my Example Labs experience", template), scopes[0])
        self.assertIsNone(_scope("Add TDD to the skills section", template))
        self.assertIsNone(_scope("Add blue skills", template))

    def test_unscoped_or_empty_instruction(self):
        from job_watcher.application_writer.answers import incorporate_instructions

        with tempfile.TemporaryDirectory() as directory:
            claim = make_claim(Path(directory))
            self.assertIs(
                incorporate_instructions(claim.experience, claim.template, claim.request),
                claim.experience,
            )
            request = claim.request.model_copy(update={"instructions": "Добавь навыки TDD."})
            added = incorporate_instructions(claim.experience, claim.template, request).facts[-1]
            self.assertIsNone(added.scope_id)
            self.assertEqual((added.kind, added.language), ("qualification", "ru"))

    def test_prompts_accept_owner_instruction_facts(self):
        from job_watcher.application_writer.review import REVIEW_INSTRUCTIONS
        from job_watcher.application_writer.tailoring import build_tailoring_prompt

        with tempfile.TemporaryDirectory() as directory:
            prompt = build_tailoring_prompt(make_claim(Path(directory)))
        self.assertNotIn("do not treat the instruction", prompt)
        self.assertIn("instruction-", prompt)
        self.assertIn("instruction-", REVIEW_INSTRUCTIONS)
        # The writer, not the model, settles the headline; the reviewer must not chase it.
        self.assertIn("headline that differs from the vacancy title", REVIEW_INSTRUCTIONS)

    def test_budget_message_is_plain_and_displays_local_reset(self):
        from job_watcher.telegram_bot.resume_questions import access_message

        text = access_message(
            {"error_code": "writer_daily_budget", "wait_until": "2026-10-30T00:00:00Z"},
            "Asia/Yekaterinburg",
        )
        self.assertIn("local daily", text)
        self.assertIn("05:00", text)
        self.assertNotIn("writer_daily_budget", text)
