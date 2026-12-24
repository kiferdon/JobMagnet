"""Private resume inputs retain originals and separate evidence from layout."""

from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from job_watcher.application_writer.artifacts import ArtifactStore
from job_watcher.application_writer.experience import (
    load_experience,
    draft_experience,
    CandidateFact,
)
from job_watcher.application_writer.latex_intake import scan_latex
from job_watcher.application_writer.templates import (
    TemplateRegistration,
    register_template,
    render_template,
    template_facts,
)


SOURCE = r"""\documentclass{moderncv}
\newcommand*{\customcventry}[7][.13em]{#2 #3 #4 #5 #6 #7}
\begin{document}
\section{Summary}
Engineer building reliable systems.
\section{Work Experience}
\customcventry{2023--present}{Example}{Engineer}{Remote}{}{
\begin{itemize}
\item Built {nested {content}} and \textbf{fast} systems.
% \item This is a comment, not a bullet.
\item Improved correctness.
\end{itemize}}
\section{Education}
University, 2020.
\section{Skills}
\begin{itemize}
\item C++, Python.
\end{itemize}
\end{document}
"""

INVENTORY = """# Candidate experience
Inventory-Version: 1

## cpp
Status: confirmed
Kind: skill
Language: en
Source: resume:cpp-en#skills
Text:
C++ development with multithreading.

## project
Status: needs_confirmation
Kind: project
Language: en
Source: owner:intake
Text:
An ongoing personal project.
"""


class ResumeInputTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def inventory(self, value=INVENTORY):
        path = self.root / "experience.md"
        path.write_text(value)
        path.chmod(0o600)
        return path

    def register(self, ident="cpp-en", **kwargs):
        bundle = self.root / ident
        bundle.mkdir(exist_ok=True)
        (bundle / "main.tex").write_text(SOURCE)
        registration = TemplateRegistration(
            template_id=ident,
            version=1,
            market="international",
            language="en",
            **kwargs,
        )
        store = ArtifactStore(self.root / "artifacts")
        return register_template(bundle, registration, store)

    def test_only_confirmed_inventory_facts_enter_generation(self):
        snapshot = load_experience(self.inventory())
        self.assertEqual([fact.fact_id for fact in snapshot.confirmed_facts], ["cpp"])
        self.assertEqual(len(snapshot.sha256), 64)
        for bad in (
            INVENTORY + INVENTORY[INVENTORY.index("## cpp") :],
            INVENTORY.replace("Status: confirmed", "Status: confirmed\nStatus: excluded"),
            INVENTORY.replace("Kind: skill", "Secret: ignored\nKind: skill"),
        ):
            with self.subTest(bad=bad[:30]), self.assertRaises(ValueError):
                load_experience(self.inventory(bad))

    def test_imported_facts_are_never_silently_confirmed(self):
        fact = CandidateFact(
            fact_id="cpp",
            status="confirmed",
            kind="skill",
            language="en",
            sources=["resume:cpp-en"],
            text="C++ development",
        )
        snapshot = load_experience(self.inventory(draft_experience([fact])))
        self.assertEqual(snapshot.confirmed_facts, [])

    def test_template_registration_preserves_originals_and_nested_structure(self):
        template = self.register()
        self.assertEqual((self.root / "cpp-en/main.tex").read_text(), SOURCE)
        self.assertEqual(template.metadata.language, "en")
        self.assertIn("summary", {b.id for b in template.bindings})
        self.assertEqual(sum(b.kind == "items" for b in template.bindings), 2)
        spans = [
            s for s in scan_latex(SOURCE) if s.command == "customcventry" and len(s.arguments) == 6
        ]
        self.assertEqual(len(spans), 1)
        rendered = render_template(template, {"summary": ["C++ & Python_ developer"]})
        self.assertIn(r"C++ \& Python\_ developer", rendered)
        self.assertIn(r"\documentclass{moderncv}", rendered)
        self.assertIn("University, 2020.", rendered)
        self.assertIn("2023--present", rendered)
        facts = template_facts(template)
        self.assertTrue(any("2023--present" in f.text and "Example" in f.text for f in facts))

    def test_related_resume_roles_are_available_without_reassigning_employers(self):
        bundle = self.root / "combined"
        bundle.mkdir()
        (bundle / "main.tex").write_text(SOURCE)
        other = SOURCE.replace("{Example}", "{Other employer}").replace(
            "2023--present", "2025--2026"
        )
        template = register_template(
            bundle,
            TemplateRegistration(
                template_id="cpp-en",
                version=1,
                market="international",
                language="en",
            ),
            ArtifactStore(self.root / "combined-objects"),
            related_sources=[other],
        )
        self.assertEqual((bundle / "main.tex").read_text(), SOURCE)
        self.assertIn("Example", template.source)
        self.assertIn("Other employer", template.source)
        self.assertEqual(len(template.experience_entries), 2)
        other_entry = next(
            e
            for e in template.experience_entries
            if "Other employer" in template.source[e.start : e.end]
        )
        rendered = render_template(template, {}, excluded_roles=[other_entry.scope_id])
        self.assertNotIn("Other employer", rendered)
        self.assertIn("Example", rendered)
        self.assertIn("University, 2020.", rendered)

    def test_template_source_symlinks_rejected(self):
        bundle = self.root / "bad"
        bundle.mkdir()
        (bundle / "main.tex").symlink_to(self.inventory())
        metadata = TemplateRegistration(template_id="cpp-en", version=1, language="en")
        with self.assertRaises(ValueError):
            register_template(bundle, metadata, ArtifactStore(self.root / "objects"))

    def test_templates_field_limits_a_fact_to_named_templates(self):
        from job_watcher.application_writer.experience import draft_experience, parse_experience

        restricted = INVENTORY.replace(
            "Source: resume:cpp-en#skills", "Templates: gamedev, hft\nSource: resume:cpp-en#skills"
        )
        inventory = parse_experience(restricted.encode())
        self.assertEqual(inventory.facts[0].templates, ["gamedev", "hft"])
        self.assertEqual([f.fact_id for f in inventory.facts_for("hft")], ["cpp"])
        self.assertEqual(inventory.facts_for("cpp"), [])
        self.assertIn("Templates: gamedev, hft\n", draft_experience(inventory.facts))
        self.assertIsNone(parse_experience(INVENTORY.encode()).facts[0].templates)
        for value in ("", "gamedev,", "gamedev, gamedev", "Game Dev"):
            with self.assertRaises(ValueError):
                parse_experience(
                    INVENTORY.replace(
                        "Source: resume:cpp-en#skills",
                        f"Templates: {value}\nSource: resume:cpp-en#skills",
                    ).encode()
                )

    def test_retired_market_and_family_are_accepted_and_ignored(self):
        legacy = TemplateRegistration.model_validate(
            dict(template_id="cpp", version=1, job_family="cpp", market="russia", language="ru")
        )
        self.assertNotIn("market", legacy.model_dump())
        self.assertNotIn("job_family", legacy.model_dump())
        for field, value in (("market", "moon"), ("job_family", "web")):
            with self.assertRaises(ValueError):
                TemplateRegistration.model_validate(
                    {"template_id": "cpp", "version": 1, field: value, "language": "ru"}
                )

    def test_braced_summary_and_skill_rows_keep_layout_wrappers(self):
        bundle = self.root / "braced"
        bundle.mkdir()
        source = SOURCE.replace(
            "Engineer building reliable systems.", "{Engineer building reliable systems.}"
        )
        source = source.replace(
            "\\begin{itemize}\n\\item C++, Python.\n\\end{itemize}",
            "{\\textbf{Languages:} C++, Python.}\\\\\n{\\textbf{Tools:} Git, Linux.}\\\\",
        )
        (bundle / "main.tex").write_text(source)
        template = register_template(
            bundle,
            TemplateRegistration(
                template_id="cpp-en",
                version=1,
                market="international",
                language="en",
            ),
            ArtifactStore(self.root / "objects"),
        )
        self.assertTrue(all(b.end > b.start for b in template.bindings))
        rendered = render_template(
            template, {"summary": ["New summary"], "skills-1": ["C++, Rust"]}
        )
        self.assertIn("{New summary}", rendered)
        self.assertIn(r"{\textbf{Languages:} C++, Rust}", rendered)
        self.assertIn(r"{\textbf{Tools:} Git, Linux.}", rendered)

    def test_artifact_owner_checks_and_checksum_survive_reopening(self):
        store = ArtifactStore(self.root / "artifacts")
        job = uuid4()
        item = store.put("42", job, "pdf", b"%PDF-example", filename="resume.pdf")
        reopened = ArtifactStore(self.root / "artifacts")
        with reopened.open("42", job, item.artifact_id) as stream:
            self.assertEqual(stream.read(), b"%PDF-example")
        with self.assertRaises(ValueError):
            reopened.open("43", job, item.artifact_id)
        with self.assertRaises(ValueError):
            reopened.open("42", uuid4(), item.artifact_id)
        with self.assertRaises(ValueError):
            store.put("42", job, "pdf", b"data", filename="../resume.pdf")

    def test_private_store_can_be_created_below_existing_public_parent(self):
        parent = self.root / "existing"
        parent.mkdir(mode=0o755)
        parent.chmod(0o755)
        store = ArtifactStore(parent / "writer" / "objects")
        item = store.put("42", uuid4(), "pdf", b"%PDF-example", filename="resume.pdf")
        self.assertEqual(parent.stat().st_mode & 0o777, 0o755)
        self.assertEqual(store.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(
            (store.root / item.artifact_id.hex / "content").stat().st_mode & 0o777, 0o600
        )


if __name__ == "__main__":
    unittest.main()
