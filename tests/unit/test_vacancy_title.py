import unittest

from job_watcher.telegram_bot.preparation import vacancy_title


class VacancyTitleTests(unittest.TestCase):
    def test_preview_identity_is_preferred_and_unknown_employer_is_omitted(self):
        self.assertEqual(
            vacancy_title(
                {
                    "facts": {"role": None, "company": None},
                    "preview": {"role": {"value": "Game AI Engineer"}, "company": None},
                }
            ),
            "Game AI Engineer",
        )
        self.assertEqual(
            vacancy_title(
                {
                    "facts": {"role": "Engineer", "company": "FactsCo"},
                    "preview": {
                        "role": {"value": "Senior Engineer"},
                        "company": {"value": "PreviewCo"},
                    },
                }
            ),
            "PreviewCo — Senior Engineer",
        )
        self.assertEqual(vacancy_title({"facts": {}}), "Vacancy")


if __name__ == "__main__":
    unittest.main()
