import unittest

from job_watcher.application_writer.experience_layout import (
    experience_entry_spans,
    merge_experience_sources,
)

LAYOUT = r"""\documentclass{moderncv}
\newcommand*{\customcventry}[7][.13em]{#2 #3 #4 #5 #6 #7}
\begin{document}
\section{%s}
%s
\section{Education}
University, 2020.
\end{document}
"""


def entry(dates, company, marker=None):
    prefix = f"% jm:role-id: {marker}\n" if marker else ""
    return (
        prefix + r"\customcventry{" + dates + "}{" + company + r"}{Engineer}{Remote}{}{"
        "\n\\begin{itemize}\n\\item Built systems.\n\\end{itemize}}\n"
    )


def source(*entries, heading="Work Experience"):
    return LAYOUT % (heading, "".join(entries))


def scopes(text):
    return [e.scope_id for e in experience_entry_spans(text)]


class RoleScopeTests(unittest.TestCase):
    def test_company_slug_and_start_year_ignore_end_wording(self):
        styled = r"{\color{blue}\href{https://example.test/}{(Example Labs, a Group Company)}}"
        for dates in ["2024 -- Present", "2024 -- н.в.", "2024 ‐ 2026", "2024--2025"]:
            with self.subTest(dates=dates):
                self.assertEqual(
                    scopes(source(entry(dates, styled))),
                    ["role:example-labs-a-group-company-2024"],
                )

    def test_language_of_surrounding_layout_does_not_change_ids(self):
        english = source(
            entry("2022 -- 2024", "(Example Studio)"), entry("2021 -- 2022", "Example Works")
        )
        russian = source(
            entry("2022 -- 2024", "(Example Studio)"),
            entry("2021 -- 2022", "Example Works"),
            heading="Опыт работы",
        )
        self.assertEqual(scopes(english), ["role:example-studio-2022", "role:example-works-2021"])
        self.assertEqual(scopes(english), scopes(russian))

    def test_non_latin_company_or_missing_year_requires_marker(self):
        for text in [
            source(entry("2020 -- 2021", "Яндекс")),
            source(entry("since forever", "Example")),
            source(entry("2020 -- 2021", "{}")),
        ]:
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "jm:role-id"):
                experience_entry_spans(text)
        marked = source(entry("2020 -- 2021", "Яндекс", marker="yandex-2020"))
        self.assertEqual(scopes(marked), ["role:yandex-2020"])

    def test_same_company_and_start_year_requires_distinct_markers(self):
        duplicate = source(entry("2020 -- 2021", "Example"), entry("2020 -- 2020", "Example"))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            experience_entry_spans(duplicate)
        marked = source(
            entry("2020 -- 2021", "Example", marker="example-senior-2020"),
            entry("2020 -- 2020", "Example"),
        )
        self.assertEqual(scopes(marked), ["role:example-senior-2020", "role:example-2020"])

    def test_invalid_marker_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid jm:role-id"):
            experience_entry_spans(source(entry("2020 -- 2021", "Example", marker="Bad_ID")))

    def test_marker_belongs_to_its_entry_span(self):
        text = source(
            entry("2022 -- 2024", "Later"), entry("2020 -- 2021", "Example", marker="custom-2020")
        )
        first, second = experience_entry_spans(text)
        self.assertNotIn("jm:role-id", text[first.start : first.end])
        self.assertTrue(text[second.start : second.end].startswith("% jm:role-id: custom-2020"))
        merged, _ = merge_experience_sources(source(entry("2023 -- 2024", "Newest")), [text], "en")
        self.assertEqual(
            scopes(merged), ["role:newest-2023", "role:later-2022", "role:custom-2020"]
        )


if __name__ == "__main__":
    unittest.main()
