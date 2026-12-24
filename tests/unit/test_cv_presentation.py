"""Dedicated language skills stay separate from development skills."""

import json
from pathlib import Path
import tempfile
import unittest

from job_watcher.application_writer.artifacts import ArtifactStore
from job_watcher.application_writer.presentation import (
    accepted_headline,
    normalize_presentation,
    presentation_context,
    presentation_findings,
)
from job_watcher.application_writer.review import ReviewFinding, validate_review
from job_watcher.application_writer.tailoring import (
    TailoredContent,
    build_tailoring_prompt,
    validate_tailoring,
)
from job_watcher.application_writer.templates import TemplateRegistration, register_template
from tests.unit.test_resume_inputs import SOURCE
from tests.unit.test_tailoring import make_claim, tailored_answer


class PresentationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.claim = make_claim(self.root)

    def template(self, rows, *, section="Skills", preamble=""):
        bundle = self.root / "labelled"
        bundle.mkdir(exist_ok=True)
        source = SOURCE.replace(
            "\\begin{itemize}\n\\item C++, Python.\n\\end{itemize}", rows
        ).replace(r"\section{Skills}", "\\section{" + section + "}")
        source = source.replace(r"\begin{document}", preamble + r"\begin{document}")
        (bundle / "main.tex").write_text(source)
        return register_template(
            bundle,
            TemplateRegistration(
                template_id="labelled",
                version=1,
                owner_id="42",
                market="international",
                language="en",
            ),
            ArtifactStore(self.root / "labelled-objects"),
        )

    def content(self, template, text, *, emphasis=None):
        answer = tailored_answer()
        answer["blocks"] = [
            dict(
                binding_id=b.id,
                entries=[
                    dict(
                        text=text if b.id.startswith("skills-") else "C++ systems",
                        fact_ids=["cpp"],
                        emphasis=emphasis or [],
                    )
                ],
            )
            for b in template.bindings
        ]
        return TailoredContent.model_validate(answer)

    def test_fixed_escaped_language_row_reserves_names_and_preserves_other_scopes(self):
        template = self.template(
            r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Core:} Algorithms}"
        )
        content = self.content(template, "c++17, C#, PYTHON; STL, CMake", emphasis=["STL"])
        self.assertTrue(presentation_findings(content, template))
        normalized = normalize_presentation(content, template)
        self.assertEqual(normalized.blocks[-1].entries[0].text, "STL, CMake")
        self.assertEqual(normalized.blocks[-1].entries[0].emphasis, [])
        self.assertEqual(normalized.blocks[0].entries[0].text, "C++ systems")
        self.assertEqual(normalized.blocks[1].entries[0].text, "C++ systems")
        self.assertEqual(content.blocks[-1].entries[0].text, "c++17, C#, PYTHON; STL, CMake")
        self.assertEqual(normalize_presentation(normalized, template), normalized)
        self.assertEqual(presentation_findings(normalized, template), [])

    def test_generated_text_is_never_bold(self):
        template = self.template(r"{\textbf{Core:} Algorithms}")
        content = self.content(template, "STL, CMake", emphasis=["C++"])
        skills = content.blocks[-1]
        entry = skills.entries[0].model_copy(update={"emphasis": ["STL"]})
        content = content.model_copy(
            update={
                "blocks": [*content.blocks[:-1], skills.model_copy(update={"entries": [entry]})]
            }
        )
        normalized = normalize_presentation(content, template)
        self.assertEqual(normalized.blocks[0].binding_id, "summary")
        self.assertEqual(normalized.blocks[0].entries[0].emphasis, [])
        self.assertEqual(normalized.blocks[1].binding_id, "experience-1")
        self.assertEqual(normalized.blocks[1].entries[0].emphasis, [])
        self.assertEqual(normalized.blocks[-1].entries[0].emphasis, [])
        self.assertEqual(normalize_presentation(normalized, template), normalized)

    def test_header_takes_a_short_clear_vacancy_role_or_the_standard_title(self):
        for text, language, expected in [
            ("Senior C++ Developer", "en", "Senior C++ Developer"),
            ("  Senior   Gameplay Engineer ", "en", "Senior Gameplay Engineer"),
            ("Senior C++ Developer", "ru", "Senior C++ Developer"),
            ("Программист игрового AI", "ru", "Программист игрового AI"),
            ("Программист игрового AI", "en", None),
            ("Senior product developer of terminal applications on Linux", "en", None),
            ("Senior C++/Rust/GO Backend AI Developer", "en", None),
            ("Senior C++ Developer (Fintech)", "en", "Senior C++ Developer"),
            ("Senior C++ Developer (Low-Latency Platform)", "en", "Senior C++ Developer"),
            (
                "Senior C++ Разработчик (Платформа 1С:Предприятие)",
                "ru",
                "Senior C++ Разработчик",
            ),
            ("Senior (Lead) C++ Engineer", "en", "Senior C++ Engineer"),
            ("Senior C++ Developer (Fintech", "en", None),
            ("(Fintech)", "en", None),
            ("Senior Engineer, Gameplay", "en", None),
            ("Senior Engineer, Gameplay (C++)", "en", None),
            ("A very long single role title that exceeds", "en", None),
            ("", "en", None),
            (None, "en", None),
            ("2024", "en", None),
        ]:
            self.assertEqual(accepted_headline(text, language), expected, text)
        template = self.template(r"{\textbf{Core:} Algorithms}")
        content = self.content(template, "STL").model_copy(
            update={"headline": "Senior C++/Rust Developer"}
        )
        self.assertIsNone(normalize_presentation(content, template).headline)
        content = content.model_copy(update={"headline": "Senior C++ Developer"})
        self.assertEqual(normalize_presentation(content, template).headline, "Senior C++ Developer")

    def test_unbound_core_duplicate_blocks_empty_review_without_mutating_template(self):
        template = self.template(
            r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Core:} C++, C\#, STL}"
        )
        original = template.model_dump()
        content = self.content(template, "STL")
        content.blocks[1].entries.clear()
        normalized = normalize_presentation(content, template)
        self.assertEqual(normalized, content)
        findings = presentation_findings(normalized, template)
        self.assertEqual(len(findings), 1)
        self.assertIsNone(findings[0]["binding_id"])
        self.assertEqual(findings[0]["fact_ids"], [])
        self.assertIn("template", findings[0]["message"])
        claim = self.claim.model_copy(update={"template": template})
        report = validate_review({"findings": []}, claim, content.model_dump())
        self.assertEqual(report["findings"], findings)
        self.assertEqual(template.model_dump(), original)

    def test_merged_findings_keep_citations_within_review_contract(self):
        template = self.template(
            r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Core:} Algorithms}"
        )
        content = self.content(template, "C++ development")
        first = (
            content.blocks[-1]
            .entries[0]
            .model_copy(update={"fact_ids": [f"fact-{index}" for index in range(20)]})
        )
        second = first.model_copy(
            update={
                "text": "Python development",
                "fact_ids": [f"fact-{index}" for index in range(20, 31)],
            }
        )
        content.blocks[-1].entries[:] = [first, second]
        findings = presentation_findings(content, template)
        self.assertTrue(findings)
        for finding in findings:
            self.assertLessEqual(len(finding["fact_ids"]), 30)
            ReviewFinding.model_validate(finding)
        self.assertEqual(findings, presentation_findings(content, template))

    def test_russian_scope_and_editable_languages_use_current_content(self):
        template = self.template(
            r"{\textbf{Языки:} C++, Python}; {\textbf{Разработка:} Algorithms}", section="Навыки"
        )
        content = self.content(template, "Python; C++20; CMake")
        content.blocks[-2].entries[0] = (
            content.blocks[-2].entries[0].model_copy(update={"text": "Python"})
        )
        normalized = normalize_presentation(content, template)
        self.assertEqual(normalized.blocks[-1].entries[0].text, "C++20; CMake")
        self.assertEqual(normalized.blocks[-2].entries[0].text, "Python")

    def test_ambiguous_embedded_claims_and_boundaries_are_conservative(self):
        template = self.template(
            r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Development:} Algorithms}"
        )
        content = self.content(
            template, "Modern C++ development; Python.NET; C#/.NET; CMake; CPython"
        )
        normalized = normalize_presentation(content, template)
        self.assertEqual(normalized, content)
        findings = presentation_findings(normalized, template)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["binding_id"], "skills-1")
        self.assertEqual(findings[0]["fact_ids"], ["cpp"])
        clean = self.content(template, "CPython; CMake; ABC#; C++Builder; Pythonic")
        self.assertEqual(presentation_findings(clean, template), [])

    def test_all_duplicate_entry_is_removed_without_empty_text_and_emphasis_stays_valid(self):
        template = self.template(
            r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Core:} Algorithms}"
        )
        content = self.content(template, "C++, Python", emphasis=["C++, Python"])
        self.assertEqual(normalize_presentation(content, template).blocks[-1].entries, [])
        content = self.content(template, "C++, STL, CMake", emphasis=["C++, STL", "CMake"])
        normalized = normalize_presentation(content, template)
        self.assertEqual(normalized.blocks[-1].entries[0].text, "STL, CMake")
        self.assertEqual(normalized.blocks[-1].entries[0].emphasis, [])

    def test_context_exposes_only_language_occupancy_and_exact_core_scope(self):
        template = self.template(
            r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Engines:} Unreal Engine 5}; {\textbf{Core:} Algorithms}"
        )
        context = presentation_context(template)
        self.assertEqual(context["core_bindings"], ["skills-2"])
        self.assertEqual(
            context["dedicated_language_rows"][0]["languages"], ["C++", "C#", "Python"]
        )
        claim = self.claim.model_copy(update={"template": template})
        prompt = build_tailoring_prompt(claim)
        self.assertIn("presentation", json.loads(prompt.split("\n", 1)[1])["layout"])
        self.assertNotIn("Unreal Engine 5", prompt)
        self.assertIn("not candidate facts", prompt)

    def test_standalone_terminal_punctuation_and_noop_spacing(self):
        template = self.template(
            r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Core:} Algorithms}"
        )
        content = self.content(template, "STL, CMake; C++. Python")
        self.assertEqual(normalize_presentation(content, template), content)
        content = self.content(template, "C++; Python.")
        self.assertEqual(normalize_presentation(content, template).blocks[-1].entries, [])
        content = self.content(template, "  STL;; CMake  ")
        self.assertEqual(normalize_presentation(content, template), content)

    def test_preamble_sections_do_not_establish_language_occupancy(self):
        template = self.template(
            r"{\textbf{Core:} Algorithms}",
            preamble=r"\section{Skills}{\textbf{Languages:} C++20, C\#, Python}",
        )
        content = self.content(template, "C++, Python, STL")
        self.assertEqual(presentation_context(template)["dedicated_language_rows"], [])
        self.assertEqual(normalize_presentation(content, template), content)

    def test_unlabelled_or_other_section_rows_do_not_establish_policy(self):
        content = self.content(self.claim.template, "C++, Python, STL")
        self.assertEqual(normalize_presentation(content, self.claim.template), content)
        template = self.template(
            r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Core:} Algorithms}",
            section="Education",
        )
        self.assertEqual(presentation_context(template)["dedicated_language_rows"], [])

    def test_original_invalid_evidence_or_emphasis_cannot_be_laundered_by_removal(self):
        template = self.template(
            r"{\textbf{Languages:} C++20, C\#, Python}; {\textbf{Core:} Algorithms}"
        )
        claim = self.claim.model_copy(update={"template": template})
        content = self.content(template, "C++", emphasis=[])
        content.blocks[1].entries.clear()
        content.blocks[-1].entries[0] = (
            content.blocks[-1].entries[0].model_copy(update={"fact_ids": ["invented"]})
        )
        with self.assertRaisesRegex(ValueError, "unsupported"):
            validate_tailoring(content.model_dump(), claim)
        content.blocks[-1].entries[0] = (
            content.blocks[-1].entries[0].model_copy(update={"fact_ids": ["cpp"]})
        )
        content.blocks[-1].entries[0] = (
            content.blocks[-1].entries[0].model_copy(update={"emphasis": ["missing"]})
        )
        with self.assertRaisesRegex(ValueError, "emphasis"):
            validate_tailoring(content.model_dump(), claim)
        content.blocks[-1].entries[0] = (
            content.blocks[-1].entries[0].model_copy(update={"emphasis": ["C++"]})
        )
        self.assertEqual(validate_tailoring(content.model_dump(), claim).blocks[-1].entries, [])
