from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
import unittest

from tests.live_helpers import make_live_evaluation


class VisibleHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            raise AssertionError("unbalanced HTML")

    def handle_data(self, data):
        self.text.append(data)


def card(**changes):
    base = make_live_evaluation()
    facts = base.facts.model_copy(
        update={
            "company": "Synthetic & Systems",
            "role": "Senior C++ Engineer",
            "work_arrangement": "remote",
            "hiring_countries": ["RU"],
            "company_website_url": "https://company.example.test/",
            "company_careers_url": "https://company.example.test/careers?a=1&b=2",
            "skills": [f"skill-{i}" for i in range(12)],
            **changes,
        }
    )
    result = base.profile_results[0].model_dump()
    from job_watcher.contracts.scored import ScoredMatchResult

    result.update(
        score=Decimal("0.90"),
        coverage=Decimal("0.44"),
        evaluator_version="rules-v3",
        score_state="scored",
        breakdown=[],
        unknown=[
            "required: compensation at_least",
            "required: working_languages subset_of",
            "required: hiring_countries intersects",
            "required: experience_years_min at_most",
            "overall: Required Python and backend/cloud experience are not established by the supplied profile.",
        ],
        satisfied=["required: skills all_of"],
    )
    return base.model_copy(
        update={"facts": facts, "profile_results": [ScoredMatchResult(**result)]}
    )


class TelegramCardTests(unittest.TestCase):
    def test_unscored_legacy_card_shows_the_strongest_profile_even_if_not_first(self):
        from job_watcher.telegram_bot.rendering import render_live_notification

        base = make_live_evaluation()
        result = base.profile_results[0]
        base = base.model_copy(
            update={
                "profile_results": [
                    result.model_copy(
                        update={"profile_name": "Rejected first", "category": "rejected"}
                    ),
                    result.model_copy(
                        update={"profile_name": "Strong second", "category": "strong"}
                    ),
                ]
            }
        )
        body = render_live_notification(base, "Asia/Yekaterinburg")
        self.assertIn("Strong second", body)
        self.assertNotIn("Rejected first", body)

    def test_approved_card_with_clickable_company_and_ten_extracted_skills(self):
        from job_watcher.telegram_bot.rendering import render_live_notification

        body = render_live_notification(card(), "Asia/Yekaterinburg")
        self.assertIn("<b>Senior C++ Engineer</b>", body)
        self.assertIn('<a href="https://company.example.test/careers?a=1&amp;b=2">', body)
        self.assertIn("Synthetic &amp; Systems", body)
        self.assertIn("Remote · Russia", body)
        self.assertIn("0.90", body)
        self.assertIn("Criteria resolved: <b>44%</b>", body)
        self.assertIn("skill-9", body)
        self.assertNotIn("skill-10", body)
        # Restated unknowns and gaps are not a separate card section.
        self.assertNotIn("Check before applying", body)
        self.assertNotIn("Python and backend/cloud", body)
        for unwanted in [
            "Unknown company",
            "Unknown role",
            "Why it fits",
            "compensation",
            "working_languages",
            "at_most",
            "required:",
            "all_of",
            "Decision:",
            "['",
            "exclusions",
            "Matches:",
        ]:
            self.assertNotIn(unwanted, body)
        self.assertIn("Published: 23 Oct, 11:00:00", body)
        self.assertIn("Detected: 23 Oct, 11:00:01", body)
        self.assertIn("Asia/Yekaterinburg", body)

    def test_geography_never_infers_worldwide_and_website_is_the_fallback(self):
        from job_watcher.telegram_bot.rendering import render_live_notification

        for countries, locations, expected in [
            (None, None, "Hiring location not specified"),
            (["*"], None, "Worldwide"),
            (None, ["Europe"], "Europe"),
            (["DE", "FR"], None, "Germany, France"),
        ]:
            with self.subTest(expected=expected):
                body = render_live_notification(
                    card(
                        hiring_countries=countries,
                        hiring_locations=locations,
                        company_careers_url=None,
                    ),
                    "Asia/Yekaterinburg",
                )
                self.assertIn("Remote · " + expected, body)
                self.assertIn('<a href="https://company.example.test/">', body)
        body = render_live_notification(
            card(company_careers_url=None, company_website_url=None), "Asia/Yekaterinburg"
        )
        self.assertIn("<b>Synthetic &amp; Systems</b>", body)

    def test_untrusted_fields_are_escaped_and_unsafe_links_are_not_rendered(self):
        from job_watcher.telegram_bot.rendering import render_live_notification

        body = render_live_notification(
            card(
                company="<script>company</script>",
                company_careers_url="javascript:alert(1)",
                company_website_url=None,
                skills=["C++ & <b>Python</b>"],
            ),
            "Asia/Yekaterinburg",
        )
        self.assertNotIn("<script>", body)
        self.assertNotIn("javascript:", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertIn("C++ &amp; &lt;b&gt;Python&lt;/b&gt;", body)

    def test_plain_legacy_results_and_missing_facts_still_render(self):
        from job_watcher.telegram_bot.rendering import render_live_notification

        body = render_live_notification(make_live_evaluation(), "Asia/Yekaterinburg")
        self.assertIn("C++ engineer", body)
        self.assertNotIn("Criteria resolved", body)
        self.assertNotIn("Why it fits", body)

    def test_multipart_html_keeps_visible_content_and_balanced_markup_within_budget(self):
        from job_watcher.telegram_bot.rich_text import split_html_notification

        source = (
            "<b>"
            + ("😀 &amp; &lt;Python&gt; " * 150)
            + '</b>\n<a href="https://example.test/a?x=1&amp;y=2">View vacancy</a>'
        )
        parts = split_html_notification(source, 256)
        visible = []
        for part in parts:
            self.assertLessEqual(len(part.encode("utf-16-le")) // 2, 256)
            parser = VisibleHTML()
            parser.feed(part)
            self.assertEqual(parser.stack, [])
            visible.extend(parser.text)
        parser = VisibleHTML()
        parser.feed(source)
        self.assertEqual("".join(visible), "".join(parser.text))
        self.assertEqual(sum("https://example.test/a" in p for p in parts), 1)
        self.assertEqual(unescape("&amp;"), "&")

    def test_oversized_anchor_falls_back_to_its_label_without_losing_rest_of_card(self):
        from job_watcher.telegram_bot.rich_text import split_html_notification

        body = '<a href="https://example.test/' + "a" * 500 + '">Company</a>\n<b>Rest</b>'
        parts = split_html_notification(body, 256)
        self.assertIn("Company", "".join(parts))
        self.assertIn("Rest", "".join(parts))
        self.assertNotIn("href=", "".join(parts))
