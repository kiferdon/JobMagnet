from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from job_watcher.application_writer.artifacts import ArtifactStore
from job_watcher.application_writer.experience_layout import merge_experience_sources
from job_watcher.application_writer.layout_context import layout_context
from job_watcher.application_writer.localization import (
    LocalizationError,
    derive_variant,
    localize_source,
    parse_binding_texts,
)
from job_watcher.application_writer.phrasebook import parse_phrasebook
from job_watcher.application_writer.templates import (
    TemplateRegistration,
    register_template,
    render_template,
)

FIXTURE = Path(__file__).parents[1] / "fixtures" / "phrasebook.json"

MASTER = r"""\documentclass[11pt]{moderncv}
\moderncvstyle{classic}
% jm:language-preamble:begin
\usepackage[utf8]{inputenc}
% jm:language-preamble:end
\name{Alex}{Example}
\newcommand*{\customcventry}[7][.13em]{#2 #3 #4 #5 #6 #7}
\begin{document}
\makecvtitle
\section{Summary}
Engineer building reliable systems.
\section{Work Experience}
% Remote is a comment and stays as written.
\customcventry{2023 -- present}{{\color{blue}\href{https://example.test/Remote}{(Example Labs)}}}{Senior C++ Software Engineer,}{Remote}{}{
\begin{itemize}
\item Built Remote systems.
\end{itemize}}
\customcventry{2020 -- 2022}{Example Works}{C++ Software Engineer,}{Remote}{}{
\begin{itemize}
\item Shipped tools.
\end{itemize}}
\section{Education}
\customcventry{2016 -- 2020}{University}{}{}{}{}
\section{Skills}
{\textbf{Languages:} C++, Python.}\\[2pt]
{\textbf{Tools:} Git, Linux.}\\
\end{document}
"""


def phrasebook(**changes):
    data = json.loads(FIXTURE.read_text())
    data.update(changes)
    return parse_phrasebook(json.dumps(data).encode())


class LocalizationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = ArtifactStore(self.root / "objects")
        self.book = phrasebook()

    def register(self, source=MASTER, language="en", name="cpp"):
        bundle = self.root / f"{name}-{language}"
        bundle.mkdir()
        (bundle / "main.tex").write_text(source)
        (bundle / "logo.txt").write_text("asset")
        return register_template(
            bundle,
            TemplateRegistration(
                template_id=name,
                version=1,
                market="international",
                language=language,
            ),
            self.store,
        )

    def test_english_master_becomes_russian_variant(self):
        master = self.register()
        variant = derive_variant(master, self.book, "ru", self.store)
        source = variant.source
        self.assertIn(r"\usepackage{polyglossia}", source)
        self.assertNotIn("inputenc", source)
        self.assertIn(r"\name{Алекс}{Пример}", source)
        for text in [
            r"\section{Профессиональное резюме}",
            r"\section{Опыт работы}",
            r"{Senior C++ Разработчик,}{Удалённо}",
            r"{C++ Разработчик,}{Удалённо}",
            r"\section{Образование}",
            r"\textbf{Языки:}",
            r"\textbf{Инструменты:}",
            "2023 -- н.в.",
            "{Университет}",
        ]:
            self.assertIn(text, source)
        # Kept terms, URLs, comments, command names and bound text are untouched.
        self.assertIn(r"\href{https://example.test/Remote}{(Example Labs)}", source)
        self.assertIn("% Remote is a comment and stays as written.", source)
        self.assertIn(r"\item Built Remote systems.", source)
        self.assertIn(r"\\[2pt]", source)
        self.assertIn(r"\moderncvstyle{classic}", source)
        self.assertEqual(variant.metadata.language, "ru")
        self.assertEqual(variant.metadata.compiler, "xelatex")
        self.assertEqual(variant.metadata.template_id, "cpp")
        self.assertEqual(variant.metadata.version, 1)

    def test_variant_keeps_binding_and_role_ids_and_requires_every_binding(self):
        master = self.register()
        variant = derive_variant(master, self.book, "ru", self.store)
        self.assertEqual(
            [(b.id, b.kind, b.scope_id, b.original_text) for b in variant.bindings],
            [(b.id, b.kind, b.scope_id, b.original_text) for b in master.bindings],
        )
        for binding in variant.bindings:
            self.assertEqual(variant.source[binding.start : binding.end], binding.original_text)
        self.assertEqual(
            [e.scope_id for e in variant.experience_entries],
            ["role:example-labs-2023", "role:example-works-2020"],
        )
        self.assertEqual(
            [e.scope_id for e in variant.experience_entries],
            [e.scope_id for e in master.experience_entries],
        )
        for entry in variant.experience_entries:
            self.assertTrue(variant.source[entry.start :].startswith(r"\customcventry"))
        self.assertEqual(variant.required_bindings, [b.id for b in variant.bindings])
        roles = {r["scope_id"] for r in layout_context(variant)["role_headings"]}
        self.assertLessEqual({e.scope_id for e in variant.experience_entries}, roles)
        rendered = render_template(variant, {"summary": ["Разработчик надёжных систем."]})
        self.assertIn("Разработчик надёжных систем.", rendered)
        self.assertNotIn("Engineer building reliable systems.", rendered)

    def test_owner_reference_text_makes_the_variant_usable_as_is(self):
        master = self.register()
        texts = {
            "summary": "Инженер надёжных систем.",
            "experience-1": "\\item Создал системы.\n\\item Ускорил сборку.\n",
            "experience-2": "\\item Выпустил инструменты.\n",
            "skills-1": "C++, Python.",
            "skills-2": "Git, Linux.",
        }
        self.assertEqual({b.id for b in master.bindings}, set(texts))
        raw = json.dumps({"bindings": texts}).encode()
        variant = derive_variant(master, self.book, "ru", self.store, parse_binding_texts(raw))
        for binding in variant.bindings:
            self.assertEqual(variant.source[binding.start : binding.end], texts[binding.id])
            self.assertEqual(binding.original_text, texts[binding.id])
        self.assertEqual([b.id for b in variant.bindings], [b.id for b in master.bindings])
        for entry in variant.experience_entries:
            self.assertTrue(variant.source[entry.start :].startswith(r"\customcventry"))
        self.assertEqual(
            [e.scope_id for e in variant.experience_entries],
            [e.scope_id for e in master.experience_entries],
        )
        self.assertEqual(variant.required_bindings, master.required_bindings)
        self.assertNotIn("Built Remote systems", variant.source)
        self.assertEqual(
            variant.layout_sha256, derive_variant(master, self.book, "ru", self.store).layout_sha256
        )
        self.assertEqual(variant.derived_from.bindings_sha256, sha256(raw).hexdigest())
        with ZipFile(
            self.store.open(
                variant.metadata.owner_id, variant.artifact.job_id, variant.artifact.artifact_id
            )
        ) as archive:
            self.assertEqual(archive.read("main.tex").decode(), variant.source)
        rendered = render_template(variant, {})
        self.assertIn("Ускорил сборку.", rendered)

    def test_reference_text_must_cover_bindings_and_keep_their_kind(self):
        master = self.register()
        full = {
            "summary": "Инженер.",
            "experience-1": "\\item Создал.\n",
            "experience-2": "\\item Выпустил.\n",
            "skills-1": "C++.",
            "skills-2": "Git.",
        }
        for texts, code in [
            ({k: v for k, v in full.items() if k != "summary"}, "binding_texts_must_cover"),
            ({**full, "extra": "x"}, "binding_texts_must_cover"),
            ({**full, "summary": "\\item Инженер."}, "invalid_binding_text"),
            ({**full, "experience-1": "Создал."}, "invalid_binding_text"),
            ({**full, "summary": "Один.\n\nДва."}, "invalid_binding_text"),
        ]:
            raw = json.dumps({"bindings": texts}).encode()
            with self.assertRaisesRegex(LocalizationError, code):
                derive_variant(master, self.book, "ru", self.store, parse_binding_texts(raw))
        for raw in [b"[]", b'{"bindings": {"summary": 1}}', b'{"bindings": {}, "x": 1}', b"\xff"]:
            with self.assertRaisesRegex(LocalizationError, "invalid_binding_texts"):
                parse_binding_texts(raw)

    def test_project_marker_scopes_a_list_outside_any_role(self):
        project = (
            "\\section{Selected Project}\n% jm:project-id: demo-engine\n{\\small\n"
            "\\begin{itemize}\n\\item Built an engine.\n\\end{itemize}}\n"
            "\\section{Work Experience}"
        )
        source = MASTER.replace("\\section{Work Experience}", project, 1)
        master = self.register(source)
        scopes = {b.id: b.scope_id for b in master.bindings}
        self.assertEqual(scopes["experience-1"], "project:demo-engine")
        self.assertEqual(scopes["experience-2"], "role:example-labs-2023")
        data = json.loads(FIXTURE.read_text())
        book = phrasebook(phrases=[*data["phrases"], {"en": "Selected Project", "ru": "Проект"}])
        variant = derive_variant(master, book, "ru", self.store)
        self.assertEqual({b.id: b.scope_id for b in variant.bindings}, scopes)
        for bad in [
            source.replace("demo-engine", "Demo Engine!"),
            MASTER.replace(
                "\\begin{itemize}\n\\item Shipped",
                "% jm:project-id: x\n\\begin{itemize}\n\\item Shipped",
            ),
            MASTER.replace("\\end{document}", "% jm:project-id: tail\n\\end{document}"),
        ]:
            with self.assertRaisesRegex(ValueError, "jm:project-id"):
                self.register(bad, name="bad" + str(len(bad)))

    def test_generated_skills_row_does_not_end_with_a_period_before_fixed_separator(self):
        source = MASTER.replace(
            "{\\textbf{Languages:} C++, Python.}\\\\[2pt]", "{\\textbf{Languages:} C++, Python};"
        )
        master = self.register(source)
        rendered = render_template(master, {"skills-1": ["C++, Go."], "skills-2": ["Git, Docker."]})
        self.assertIn("{\\textbf{Languages:} C++, Go};", rendered)
        self.assertIn("{\\textbf{Tools:} Git, Docker.}", rendered)

    def test_emptied_skills_rows_lose_their_labels_and_separators(self):
        skills = (
            "\\section{Skills}\n{\\textbf{Languages:} C++, Python};\n{\\textbf{Core:} STL};\n"
            "{\\textbf{Engines:} Unreal};\n{\\textbf{Gameplay:} GAS}.\n\\end{document}\n"
        )
        source = MASTER[: MASTER.index("\\section{Skills}")] + skills
        master = self.register(source)
        self.assertEqual(
            [b.id for b in master.bindings if b.id.startswith("skills")],
            ["skills-1", "skills-2", "skills-3", "skills-4"],
        )

        def tail(content):
            return render_template(master, content).split("\\section{Skills}\n")[1]

        self.assertEqual(
            tail({"skills-2": ["STL"], "skills-3": [], "skills-4": []}),
            "{\\textbf{Languages:} C++, Python};\n{\\textbf{Core:} STL}.\n\\end{document}\n",
        )
        self.assertEqual(
            tail({"skills-1": [], "skills-3": []}),
            "{\\textbf{Core:} STL};\n{\\textbf{Gameplay:} GAS}.\n\\end{document}\n",
        )

    def test_resume_title_names_the_candidate_and_the_header_role(self):
        from job_watcher.application_writer.templates import resume_title

        def header(line):
            return MASTER.replace("\\makecvtitle\n", "\\makecvtitle\n" + line + "\n")

        marked = header(
            "% jm:headline\n\\begin{center}\\textbf{Senior C\\# \\& Go Developer}\\end{center}"
        )
        self.assertEqual(resume_title(marked), "Alex Example Senior C# & Go Developer")
        unmarked = header("\\begin{center}\\textbf{C++/Go: Engineer}\\end{center}")
        self.assertEqual(resume_title(unmarked), "Alex Example C++ Go Engineer")
        # The skills section's bold labels are not a header role.
        self.assertEqual(
            resume_title(MASTER.replace("\\name{Alex}{Example}", "\\name{Алекс}{Пример}")),
            "Алекс Пример",
        )
        self.assertIsNone(resume_title(MASTER.replace("\\name{Alex}{Example}\n", "")))
        self.assertIsNone(resume_title(MASTER.replace("{Example}", "{}")))

    def test_headline_slot_is_translated_kept_in_place_and_replaceable(self):
        source = MASTER.replace(
            "\\makecvtitle\n",
            "\\makecvtitle\n% jm:headline\n\\begin{center}\\textbf{C++ Software Engineer}\\end{center}\n",
        )
        master = self.register(source)
        self.assertEqual(master.headline.original_text, "C++ Software Engineer")
        self.assertEqual(
            master.source[master.headline.start : master.headline.end], "C++ Software Engineer"
        )
        variant = derive_variant(master, self.book, "ru", self.store)
        slot = variant.headline
        self.assertEqual(variant.source[slot.start : slot.end], slot.original_text)
        self.assertEqual(slot.original_text, "C++ Разработчик")
        for binding in variant.bindings:
            self.assertEqual(variant.source[binding.start : binding.end], binding.original_text)
        for entry in variant.experience_entries:
            self.assertTrue(variant.source[entry.start :].startswith(r"\customcventry"))
        self.assertIn(r"\textbf{C++ Разработчик}", render_template(variant, {}))
        rendered = render_template(variant, {}, headline="Senior C# & Go Developer")
        self.assertIn(r"\textbf{Senior C\# \& Go Developer}", rendered)
        self.assertNotIn(r"\textbf{C++ Разработчик}", rendered)
        for bad in [
            source.replace("% jm:headline\n", "% jm:headline\n% jm:headline\n"),
            source.replace("\\textbf{C++ Software Engineer}", "\\textbf{\\emph{X}}"),
            MASTER.replace("\\section{Education}", "% jm:headline\n\\section{Education}"),
        ]:
            with self.assertRaisesRegex(ValueError, "jm:headline"):
                self.register(bad, name="h" + str(len(bad)))

    def test_variant_artifact_and_provenance(self):
        master = self.register()
        variant = derive_variant(master, self.book, "ru", self.store)
        with ZipFile(
            self.store.open(
                variant.metadata.owner_id, variant.artifact.job_id, variant.artifact.artifact_id
            )
        ) as archive:
            self.assertEqual(sha256(archive.read("main.tex")).hexdigest(), variant.source_sha256)
            self.assertEqual(archive.read("logo.txt"), b"asset")
            self.assertEqual(json.loads(archive.read("registration.json"))["language"], "ru")
        self.assertEqual(variant.derived_from.source_sha256, master.source_sha256)
        self.assertEqual(variant.derived_from.phrasebook_sha256, self.book.sha256)
        self.assertEqual(variant.derived_from.language, "en")
        self.assertIsNone(variant.baseline_pdf)
        self.assertIsNone(variant.compiler_image_id)
        again = derive_variant(master, self.book, "ru", self.store)
        self.assertEqual(again.source_sha256, variant.source_sha256)
        with self.assertRaisesRegex(ValueError, "variant_requires_master"):
            derive_variant(variant, self.book, "en", self.store)

    def test_untranslated_fixed_text_is_listed_and_keep_suppresses_it(self):
        master = self.register()
        data = json.loads(FIXTURE.read_text())
        phrases = [p for p in data["phrases"] if p["en"] != "Remote"]
        with self.assertRaises(LocalizationError) as caught:
            derive_variant(master, phrasebook(phrases=phrases), "ru", self.store)
        self.assertEqual(caught.exception.code, "untranslated_fixed_text")
        self.assertEqual(caught.exception.words, ("Remote",))
        variant = derive_variant(
            master, phrasebook(phrases=phrases, keep=[*data["keep"], "Remote"]), "ru", self.store
        )
        self.assertIn("{Remote}", variant.source)

    def test_russian_master_becomes_english_variant(self):
        source = (
            MASTER.replace("Summary", "Профессиональное резюме")
            .replace("Work Experience", "Опыт работы")
            .replace("{Remote}", "{Удалённо}")
            .replace("Senior C++ Software Engineer", "Senior C++ Разработчик")
            .replace("{C++ Software Engineer", "{C++ Разработчик")
            .replace("{Alex}{Example}", "{Алекс}{Пример}")
            .replace("{University}", "{Университет}")
            .replace(r"\section{Education}", r"\section{Образование}")
            .replace(r"\section{Skills}", r"\section{Навыки}")
            .replace("Languages:", "Языки:")
            .replace("Tools:", "Инструменты:")
            .replace("present", "н.в.")
        )
        master = self.register(source, "ru", "cpp-ru")
        variant = derive_variant(master, self.book, "en", self.store)
        self.assertIn(r"\name{Alex}{Example}", variant.source)
        self.assertIn(r"\section{Work Experience}", variant.source)
        self.assertIn("{Senior C++ Software Engineer,}{Remote}", variant.source)
        self.assertIn(r"\usepackage[utf8]{inputenc}", variant.source)
        self.assertEqual(variant.metadata.compiler, "pdflatex")

    def test_marker_and_language_errors(self):
        master = self.register()
        with self.assertRaisesRegex(ValueError, "same_language"):
            derive_variant(master, self.book, "en", self.store)
        unmarked = MASTER.replace("% jm:language-preamble:begin\n", "").replace(
            "% jm:language-preamble:end\n", ""
        )
        with self.assertRaisesRegex(ValueError, "missing_language_preamble"):
            localize_source(unmarked, [], self.book.phrasebook, "en", "ru")
        for broken in [
            MASTER.replace("% jm:language-preamble:end\n", ""),
            MASTER.replace(
                "% jm:language-preamble:end\n",
                "% jm:language-preamble:end\n% jm:language-preamble:end\n",
            ),
            MASTER.replace("% jm:language-preamble:end\n", "").replace(
                r"\end{document}", "% jm:language-preamble:end\n\\end{document}"
            ),
        ]:
            with self.subTest(broken=broken[:0]), self.assertRaisesRegex(ValueError, "markers"):
                self.register(broken, name=f"broken{len(broken)}")

    def test_layout_options_addresses_and_column_specs_are_not_prose(self):
        source = (
            "\\documentclass{moderncv}\n% jm:language-preamble:begin\n"
            "\\usepackage[utf8]{inputenc}\n% jm:language-preamble:end\n\\begin{document}\n"
            "\\makebox[\\textwidth][c]{\\begin{tabular}{@{}c@{\\quad}c@{}}"
            "\\href{mailto:alex@example.test}{alex@example.test} & "
            "\\href{https://example.test/in/alex}{https://example.test/in/alex} & Remote"
            "\\end{tabular}}\n"
            "\\begin{itemize}[leftmargin=0.6cm, label={\\textbullet}]\n\\item Remote\n"
            "\\end{itemize}\\\\[2pt]\n$x_{label}$\n\\end{document}\n"
        )
        variant, _, texts = localize_source(source, [], self.book.phrasebook, "en", "ru")
        self.assertEqual(variant.count("Удалённо"), 2)
        self.assertIn("[leftmargin=0.6cm, label={\\textbullet}]", variant)
        self.assertIn("{alex@example.test}", variant)
        empty = phrasebook(phrases=[], keep=[]).phrasebook
        from job_watcher.application_writer.localization import untranslated_words

        _, _, texts = localize_source(source, [], empty, "en", "ru")
        self.assertEqual(untranslated_words(texts, empty, "ru"), ["Remote"])

    def test_phrase_with_latex_special_characters_matches_its_escaped_form(self):
        data = json.loads(FIXTURE.read_text())
        data["phrases"].append({"en": "C# Developer", "ru": "C# Разработчик"})
        book = parse_phrasebook(json.dumps(data).encode()).phrasebook
        source = MASTER.replace("{C++ Software Engineer,}", r"{C\# Developer,}")
        variant, _, _ = localize_source(source, [], book, "en", "ru")
        self.assertIn(r"{C\# Разработчик,}", variant)

    def test_header_location_differs_from_employer_location(self):
        data = json.loads(FIXTURE.read_text())
        data["phrases"] += [
            {"en": "Helsinki, Finland", "ru": "Хельсинки, Финляндия"},
            {"en": "Helsinki, Finland", "ru": "Финляндия", "scope": "header"},
        ]
        book = parse_phrasebook(json.dumps(data).encode())
        source = MASTER.replace(
            r"\makecvtitle", r"\makecvtitle" + "\n\\textbf{Helsinki, Finland}"
        ).replace(
            "{Example Works}{C++ Software Engineer,}{Remote}",
            "{Example Works}{C++ Software Engineer,}{Helsinki, Finland}",
        )
        master = self.register(source)
        variant = derive_variant(master, book, "ru", self.store)
        self.assertIn(r"\textbf{Финляндия}", variant.source)
        self.assertIn("{C++ Разработчик,}{Хельсинки, Финляндия}", variant.source)
        self.assertNotIn("{Финляндия}", variant.source.split(r"\section{Опыт работы}")[1])

    def test_csharp_is_escaped_in_fixed_text_and_generated_content(self):
        data = json.loads(FIXTURE.read_text())
        data["phrases"].append({"en": "C# Software Engineer", "ru": "C# Разработчик"})
        book = parse_phrasebook(json.dumps(data).encode())
        master = self.register(
            MASTER.replace("{C++ Software Engineer,}", r"{C\# Software Engineer,}")
        )
        variant = derive_variant(master, book, "ru", self.store)
        self.assertIn(r"{C\# Разработчик,}", variant.source)
        self.assertNotRegex(variant.source, r"[^\\]# Разработчик")
        rendered = render_template(variant, {"summary": ["Пишу на C# и C++."]})
        self.assertIn(r"Пишу на C\# и C++.", rendered)

    def test_related_foreign_roles_use_the_phrasebook(self):
        russian = (
            MASTER.replace("Work Experience", "Опыт работы")
            .replace("{Example Works}", "{Other Studio}")
            .replace("2020 -- 2022", "2018 -- 2019")
        )
        merged, required = merge_experience_sources(
            MASTER.replace("C++ Software Engineer,}{Remote}", "C++ Software Engineer,}{Remote}"),
            [russian],
            "en",
            self.book.phrasebook,
        )
        self.assertIn(r"{Other Studio}", merged)
        self.assertEqual(required, {"role:other-studio-2018"})
        merged_ru, _ = merge_experience_sources(
            russian,
            [MASTER.replace("2020 -- 2022", "2015 -- 2016").replace("Example Works", "Old")],
            "ru",
            self.book.phrasebook,
        )
        self.assertIn(r"{C++ Разработчик,}{Удалённо}", merged_ru)


if __name__ == "__main__":
    unittest.main()
