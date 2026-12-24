"""Synthetic readable-page and exact public-post regression coverage."""

import json
import unittest

from job_watcher.domain.job_links import candidate_job_link
from job_watcher.web_reader.job_pages import PageError, extract_job_page

DESCRIPTION = (
    "<h1>We are hiring a ceramic conservator</h1>"
    "<p>Join our small restoration team to preserve historic objects for future exhibitions.</p>"
    "<h2>Responsibilities</h2><p>You will restore ceramic collections and document every treatment.</p>"
    "<h2>Requirements</h2><p>Experience with conservation materials and careful written records required.</p>"
    "<h2>Conditions</h2><p>Full-time remote work within eligible countries only. No visa sponsorship.</p>"
)
POST = "https://www.linkedin.com/posts/person_hiring-activity-123-example"


def card(text=DESCRIPTION, *, activity="123", share=None, extra=""):
    attrs = f'data-activity-urn="urn:li:activity:{activity}"'
    if share:
        attrs += f' data-attributed-to-urn="urn:li:share:{share}"'
    return f'<article {attrs}><div class="attributed-text-segment-list__content">{text}</div>{extra}</article>'


class ReadablePagesTests(unittest.TestCase):
    def error(self, url, body, code="missing_description"):
        with self.assertRaises(PageError) as caught:
            extract_job_page(url, body)
        self.assertEqual(caught.exception.code, code)

    def test_generic_regions_keep_complete_restrictions_and_strip_furniture(self):
        for region in ("main", "article", 'div role="main"', 'div class="job-description"'):
            tag = region.split()[0]
            body = f"<{region}>{DESCRIPTION}<nav>Other jobs</nav><aside>Recommended</aside>"
            body += '<form>Private form</form><p hidden>Hidden</p><p aria-hidden="true">Secret</p>'
            body += '<div class="cookie-banner">Cookies</div></' + tag + ">"
            with self.subTest(region=region):
                job = extract_job_page("https://example.org/opportunity/42", body).jobs[0]
                self.assertEqual(job.source_kind, "generic_html")
                self.assertIn("No visa sponsorship.", job.text)
                for furniture in (
                    "Other jobs",
                    "Recommended",
                    "Private form",
                    "Hidden",
                    "Secret",
                    "Cookies",
                ):
                    self.assertNotIn(furniture, job.text)

    def test_russian_arbitrary_role_and_nested_duplicate_rendering(self):
        body = "<h1>Вакансия: реставратор керамики</h1><p>Приглашаем специалиста в нашу команду музея для работы с коллекцией.</p><h2>Обязанности</h2><p>Восстанавливать предметы и документировать методы обработки коллекций.</p><h2>Требования</h2><p>Опыт реставрации и аккуратное ведение записей обязательны.</p><h2>Условия</h2><p>Полная занятость, только в разрешённых странах.</p>"
        job = extract_job_page(
            "https://example.org/42",
            "<main><article>" + body + "</article></main><article>" + body + "</article>",
        ).jobs[0]
        self.assertEqual(job.text.count("Вакансия:"), 1)
        self.assertIn("только в разрешённых странах.", job.text)

    def test_conflicting_regions_are_ambiguous(self):
        self.error(
            "https://example.org/42",
            "<article>"
            + DESCRIPTION
            + "</article><article>"
            + DESCRIPTION.replace("ceramic conservator", "book restorer")
            + "</article>",
            "ambiguous_job",
        )

    def test_negative_pages_teasers_and_arbitrary_body_do_not_become_jobs(self):
        for path in ("news/42", "events/42", "about", "contact", "profile/person"):
            self.error("https://example.org/" + path, "<article>" + DESCRIPTION + "</article>")
        for extra in (
            "Read more to see the full job description",
            "Sign in to continue",
            "Description truncated",
        ):
            self.error(
                "https://example.org/42", "<main>" + DESCRIPTION + "<p>" + extra + "</p></main>"
            )
        self.error("https://example.org/42", DESCRIPTION)
        self.error(
            "https://example.org/42",
            "<article><h1>News about hiring</h1><p>"
            + ("Skills and responsibilities are changing. " * 30)
            + "</p></article>",
        )
        self.error(
            "https://example.org/42",
            "<main><h1>Ceramic conservator</h1><p>Contact us to apply.</p></main>",
        )

    def test_malformed_metadata_recovers_but_conflicting_structured_job_does_not(self):
        body = '<script type="application/ld+json">broken</script><main>' + DESCRIPTION + "</main>"
        self.assertEqual(
            extract_job_page("https://example.org/jobs/42", body).jobs[0].source_kind,
            "generic_html",
        )
        for requested, other in (
            ("https://example.org/jobs/42", "https://example.org/jobs/43"),
            ("https://example.org/job?id=42", "https://example.org/job?id=43"),
        ):
            page = (
                '<script type="application/ld+json">'
                + json.dumps({"@type": "JobPosting", "url": other, "description": "Other job"})
                + "</script><main>"
                + DESCRIPTION
                + "</main>"
            )
            if "/jobs/" in requested:
                self.error(requested, page)
            else:
                self.assertEqual(extract_job_page(requested, page).jobs, ())

    def test_direct_post_excludes_comment_and_signin_and_preserves_exact_identity(self):
        body = card(
            extra='<section class="comments"><div class="attributed-text-segment-list__content">Comment poison</div><a href="https://jobs.example.org/other">Apply</a></section>'
        )
        body += '<form><input type="password"></form>'
        job = extract_job_page(POST, body).jobs[0]
        self.assertEqual((job.url, job.source_kind), (POST, "linkedin_post"))
        self.assertIn("No visa sponsorship.", job.text)
        self.assertNotIn("Comment poison", job.text)

    def test_share_binding_structured_activity_and_mismatch(self):
        url = "https://www.linkedin.com/posts/person_hiring-share-456-example"
        data = (
            '<script type="application/ld+json">'
            + json.dumps(
                {
                    "@type": "SocialMediaPosting",
                    "@id": "https://www.linkedin.com/feed/update/urn:li:activity:123",
                    "articleBody": "Unrelated replacement",
                }
            )
            + "</script>"
        )
        self.assertEqual(
            extract_job_page(url, card(share="456") + data).jobs[0].source_kind, "linkedin_post"
        )
        self.error(url, card(share="789") + data)
        self.error(POST, card(activity="999") + '<link rel="canonical" href="' + POST + '">')
        self.error(
            POST,
            card() + card(DESCRIPTION.replace("ceramic conservator", "book restorer")),
            "ambiguous_job",
        )
        self.error(POST, card() + data.replace("activity:123", "activity:999"))

    def test_comments_and_recommended_cards_never_supply_text_or_links(self):
        self.error(
            POST,
            card("Hiring one conservator.") + '<section class="comments">' + card() + "</section>",
        )
        self.error(
            POST,
            card(
                "Hiring one conservator.",
                extra='<div class="comments">'
                + DESCRIPTION
                + '<a href="https://jobs.example.org/other">Apply</a></div>',
            ),
        )

    def test_external_plain_apply_and_short_links_are_separate_original_candidates(self):
        body = card(
            extra='<a href="https://studio.example/requisition/42">Apply</a><a href="https://lnkd.in/abc">Vacancy</a><a href="https://studio.example/about">About</a>'
        )
        page = extract_job_page(POST, body)
        self.assertEqual(page.jobs, ())
        self.assertEqual(
            page.candidate_links, ("https://studio.example/requisition/42", "https://lnkd.in/abc")
        )

    def test_wrapper_duplicates_contacts_profiles_and_news_are_not_candidates(self):
        links = '<a href="https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fstudio.example%2Frequisition%2F42">Apply</a>'
        links += '<a href="https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fjobs.example%2Fa&amp;url=https%3A%2F%2Fjobs.example%2Fb">Apply</a>'
        for link in (
            "https://www.linkedin.com/in/recruiter",
            "https://studio.example/news/42",
            "mailto:a@example.org",
            "tel:123",
        ):
            links += f'<a href="{link}">Apply</a>'
        self.assertEqual(
            extract_job_page(POST, card(extra=links)).candidate_links,
            ("https://studio.example/requisition/42",),
        )
        for path in (
            "in/recruiter",
            "company/studio",
            "pub/person",
            "messaging/thread",
            "login",
            "signup",
        ):
            self.assertIsNone(candidate_job_link("https://www.linkedin.com/" + path))
        self.assertEqual(
            candidate_job_link("https://example.org/job?refId=42"),
            "https://example.org/job?refId=42",
        )

    def test_brief_contact_multiple_roles_and_unavailable_continuation_refused(self):
        for text in (
            "Hiring a conservator. Contact us.",
            DESCRIPTION + "<h1>We are hiring a book restorer</h1>",
            DESCRIPTION + "<p>Read more to see the full job description</p>",
        ):
            self.error(POST, card(text))


class ObservedMarkupTests(unittest.TestCase):
    def test_public_card_with_comments_class_keeps_primary_text_only(self):
        body = card().replace(
            "<article ", '<article class="main-feed-activity-card-with-comments" '
        )
        self.assertEqual(extract_job_page(POST, body).jobs[0].source_kind, "linkedin_post")

    def test_workwithindies_scopes_body_with_unique_detail_title(self):
        body = (
            '<h1 class="job-title">Ceramic conservator</h1><div class="job-description w-richtext">'
            + DESCRIPTION.replace("<h1>We are hiring a ceramic conservator</h1>", "")
            + "</div><h1>Footer heading</h1><form>Private form</form>"
        )
        job = extract_job_page(
            "https://www.workwithindies.com/careers/studio-conservator", body
        ).jobs[0]
        self.assertEqual(job.title, "Ceramic conservator")
        self.assertIn("No visa sponsorship.", job.text)
        self.assertNotIn("Footer heading", job.text)


class StructuredPostIdentityTests(unittest.TestCase):
    def test_structured_activity_post_url_matches_share_card_without_becoming_alias(self):
        url = "https://www.linkedin.com/posts/person_hiring-share-456-example"
        data = {
            "@type": "SocialMediaPosting",
            "@id": "https://www.linkedin.com/posts/person_hiring-activity-123-example",
            "articleBody": "Metadata cannot replace the scoped description",
        }
        page = extract_job_page(
            url,
            card(share="456")
            + '<script type="application/ld+json">'
            + json.dumps(data)
            + "</script>",
        )
        self.assertEqual(page.jobs[0].url, url)

    def test_freelance_in_title_and_experience_alone_do_not_complete_announcement(self):
        text = (
            "<p>We are hiring a freelance ceramic conservator.</p><p>Experience with historic ceramics would be helpful.</p><p>"
            + ("Contact our team with your portfolio to learn more about this opportunity. " * 5)
            + "</p>"
        )
        with self.assertRaises(PageError):
            extract_job_page(POST, card(text))


class ConservativeScopeTests(unittest.TestCase):
    def test_editorial_event_and_listing_markup_do_not_validate_as_detail(self):
        for kind in ("Article", "NewsArticle", "Event", "ProfilePage", "CollectionPage"):
            body = (
                '<main itemscope itemtype="https://schema.org/'
                + kind
                + '">'
                + DESCRIPTION
                + "</main>"
            )
            with self.subTest(kind=kind), self.assertRaises(PageError):
                extract_job_page("https://example.org/42", body)
        with self.assertRaises(PageError):
            extract_job_page(
                "https://example.org/42",
                "<main><h1>Open positions</h1><article>" + DESCRIPTION + "</article></main>",
            )

    def test_post_unrelated_structured_job_never_overrides_primary_card(self):
        body = (
            '<script type="application/ld+json">'
            + json.dumps(
                {
                    "@type": "JobPosting",
                    "url": "https://studio.example/jobs/unrelated",
                    "description": "Unrelated job",
                }
            )
            + "</script>"
            + card()
        )
        with self.assertRaises(PageError):
            extract_job_page(POST, body)

    def test_unrelated_legacy_structured_activity_is_named_refusal(self):
        body = (
            card()
            + '<script type="application/ld+json">'
            + json.dumps(
                {"@type": "SocialMediaPosting", "@id": "https://www.linkedin.com/posts/unrelated"}
            )
            + "</script>"
        )
        with self.assertRaises(PageError):
            extract_job_page(POST, body)


class ProfileAdmissionTests(unittest.TestCase):
    def test_profile_query_cannot_relabel_contact_as_job(self):
        self.assertIsNone(candidate_job_link("https://www.linkedin.com/in/person?currentJobId=123"))


class MalformedAdmissionTests(unittest.TestCase):
    def test_malformed_wrapper_is_ignored_without_aborting_complete_post(self):
        body = card(
            extra='<a href="https://www.linkedin.com/redir/redirect?url=http%3A%2F%2F%5B">Apply</a>'
        )
        self.assertEqual(extract_job_page(POST, body).jobs[0].source_kind, "linkedin_post")

    def test_malformed_local_candidate_is_ignored(self):
        self.assertIsNone(candidate_job_link("http://["))


class ReviewCompletenessTests(unittest.TestCase):
    def assert_unavailable(self, body, *, post=False):
        with self.assertRaises(PageError) as caught:
            extract_job_page(
                POST if post else "https://example.org/opportunity/42",
                card(body) if post else "<main>" + body + "</main>",
            )
        self.assertIn(caught.exception.code, {"missing_description", "ambiguous_job"})

    def test_outer_coherent_scope_preserves_trailing_residency_restriction(self):
        tail = "<p>Applicants must hold permanent residence in Canada; contractors are not eligible.</p>"
        body = "<main><article>" + DESCRIPTION + "</article>" + tail + "</main>"
        job = extract_job_page("https://example.org/opportunity/42", body).jobs[0]
        self.assertIn("permanent residence in Canada", job.text)
        self.assertTrue(job.text.endswith("contractors are not eligible."))

    def test_coherent_scope_keeps_surrounding_conditions_and_collapses_duplicate_articles(self):
        body = (
            "<main><p>Employment is limited to residents of Canada.</p><article>"
            + DESCRIPTION
            + "</article><article>"
            + DESCRIPTION
            + "</article><p>Contractors are not eligible.</p></main>"
        )
        job = extract_job_page("https://example.org/opportunity/42", body).jobs[0]
        self.assertIn("Employment is limited to residents of Canada.", job.text)
        self.assertEqual(job.text.count("We are hiring a ceramic conservator"), 1)
        self.assertTrue(job.text.endswith("Contractors are not eligible."))

    def test_editorial_keyword_mentions_without_actual_hiring_do_not_validate(self):
        body = "<article><h1>The future of ceramic conservation</h1><p>Conservation is changing as museums reconsider their duties to the public and the skills needed to preserve fragile collections. This essay examines the experience of restoration teams across several countries and discusses why salary expectations and budgets shape the profession. Readers can compare these trends with those in other cultural institutions over the coming decade.</p></article>"
        with self.assertRaises(PageError):
            extract_job_page("https://example.org/insights/conservation", body)
        self.assert_unavailable(
            body.replace("The future of ceramic conservation", "Ceramic conservation")
        )

    def test_ordinary_role_title_with_affirmative_job_sections_remains_supported(self):
        body = DESCRIPTION.replace("We are hiring a ceramic conservator", "Ceramic conservator")
        job = extract_job_page(
            "https://example.org/opportunity/42", "<main>" + body + "</main>"
        ).jobs[0]
        self.assertEqual(job.title, "Ceramic conservator")

    def test_two_independently_described_subheading_roles_are_refused(self):
        body = "<h1>We are hiring a ceramic conservator</h1><h2>Ceramic conservator</h2><p>Responsibilities include restoring ceramic collections. Requirements include experience with conservation materials. We offer full-time employment in Canada.</p><h2>Book restorer</h2><p>Responsibilities include repairing manuscripts and documenting binding methods. Requirements include archival experience. We offer part-time employment in Germany.</p>"
        for post in (False, True):
            with self.subTest(post=post):
                self.assert_unavailable(body, post=post)

    def test_two_plain_text_role_paragraphs_are_refused_even_with_one_h1(self):
        body = "<h1>We are hiring a ceramic conservator</h1><p>Ceramic conservator. Responsibilities include restoring ceramic collections. Requirements include experience with conservation materials. We offer full-time employment in Canada.</p><p>Book restorer. Responsibilities include repairing manuscripts and documenting binding methods. Requirements include archival experience. We offer part-time employment in Germany.</p>"
        for post in (False, True):
            with self.subTest(post=post):
                self.assert_unavailable(body, post=post)

    def test_explicit_unavailable_continuations_are_refused_in_selected_content(self):
        for continuation in (
            "Sign in to see the full job description.",
            "This is only a preview. The rest of the job description is available after login.",
            "Register to access the remaining position details.",
            "Read the complete description on the member site.",
            "Only an excerpt of this vacancy is shown here.",
            "Полное описание вакансии доступно после входа.",
        ):
            for post in (False, True):
                with self.subTest(continuation=continuation, post=post):
                    self.assert_unavailable(DESCRIPTION + "<p>" + continuation + "</p>", post=post)

    def test_optional_login_widget_does_not_remove_complete_description(self):
        widget = (
            '<form><p>Sign in to see the full job description.</p><input type="password"></form>'
        )
        body = "<main>" + DESCRIPTION + widget + "</main>"
        self.assertEqual(
            extract_job_page("https://example.org/opportunity/42", body).jobs[0].source_kind,
            "generic_html",
        )
        self.assertEqual(
            extract_job_page(POST, card(DESCRIPTION + widget)).jobs[0].source_kind, "linkedin_post"
        )


class PlainPostRoleSectionsTests(unittest.TestCase):
    def test_two_role_sections_in_one_plain_text_paragraph_are_refused(self):
        text = "<h1>We are hiring a ceramic conservator</h1><p>Ceramic conservator<br>Responsibilities include restoring ceramic collections.<br>Requirements include experience with conservation materials.<br>We offer full-time employment in Canada.<br><br>Book restorer<br>Responsibilities include repairing manuscripts and documenting binding methods.<br>Requirements include archival experience.<br>We offer part-time employment in Germany.</p>"
        with self.assertRaises(PageError):
            extract_job_page(POST, card(text))


class ScopedReviewResidualTests(unittest.TestCase):
    def test_coherent_outer_continuation_vetoes_complete_inner_article(self):
        tail = "<p>This is only a preview. The rest of the job description is available after login.</p>"
        body = "<main><article>" + DESCRIPTION + "</article>" + tail + "</main>"
        with self.assertRaises(PageError) as caught:
            extract_job_page("https://example.org/opportunity/42", body)
        self.assertEqual(caught.exception.code, "missing_description")

    def test_editorial_sections_do_not_establish_a_vacancy(self):
        body = "<article><h1>The future of ceramic conservation</h1><h2>Responsibilities</h2><p>Responsibilities to the public are a recurring theme in museum research. This essay considers how institutions balance different pressures and what history can teach us about the conservation profession.</p><h2>Skills</h2><p>Skills and experience are discussed across the sector, but the meaning of those terms changes with every generation. Readers can compare these observations with other cultural institutions.</p></article>"
        for title in ("The future of ceramic conservation", "Ceramic conservation", "Museum work"):
            with self.subTest(title=title), self.assertRaises(PageError):
                extract_job_page(
                    "https://example.org/insights/conservation",
                    body.replace("The future of ceramic conservation", title),
                )

    def test_bare_arbitrary_role_with_applicant_commitments_remains_a_job(self):
        body = DESCRIPTION.replace("We are hiring a ceramic conservator", "Ceramic conservator")
        job = extract_job_page(
            "https://example.org/opportunity/42", "<main>" + body + "</main>"
        ).jobs[0]
        self.assertEqual(job.title, "Ceramic conservator")

    def test_optional_outer_login_widget_cannot_veto_complete_article(self):
        body = (
            "<main><article>"
            + DESCRIPTION
            + '</article><form>Sign in to see the full job description.<input type="password"></form></main>'
        )
        self.assertEqual(
            extract_job_page("https://example.org/opportunity/42", body).jobs[0].source_kind,
            "generic_html",
        )


class RetrievalReliabilityCorpusTests(unittest.TestCase):
    def test_detection_view_preserves_source_and_normalizes_only_classification(self):
        from job_watcher.web_reader.readable_pages import detection_text

        source = "🎯 𝗪𝗵𝗮𝘁 𝘆𝗼𝘂’𝗹𝗹 𝗱𝗼\n✅ You have experience"
        self.assertEqual(detection_text(source), "What you'll do\nYou have experience")
        self.assertIn("𝗪", source)

    def test_frozen_synthetic_corpus_including_held_out_split(self):
        import hashlib
        from pathlib import Path
        from job_watcher.web_reader import readable_pages
        from job_watcher.web_reader.job_pages import _HTML

        root = Path(__file__).parents[1] / "fixtures" / "retrieval_reliability"
        cases = json.loads((root / "manifest.json").read_text())
        self.assertEqual({case["split"] for case in cases}, {"train", "held_out"})
        for case in cases:
            with self.subTest(case=case["file"], split=case["split"]):
                body = (root / case["file"]).read_text()
                if not case["role"]:
                    try:
                        page = extract_job_page(case["url"], body)
                    except PageError:
                        continue
                    self.assertEqual(page.jobs, ())
                    continue
                page = extract_job_page(case["url"], body)
                self.assertEqual(len(page.jobs), 1)
                job = page.jobs[0]
                self.assertEqual(job.url, case["url"])
                for restriction in case["retained_restrictions"]:
                    self.assertIn(restriction, job.text)
                expected = readable_pages.clean(readable_pages.readable_text(_HTML(body).root))
                self.assertEqual(job.text, expected)
                self.assertEqual(
                    hashlib.sha256(job.text.encode()).hexdigest(),
                    hashlib.sha256(expected.encode()).hexdigest(),
                )

    def test_generic_description_and_company_labels_are_sections_not_roles(self):
        body = (
            "<main><h1>Senior tools engineer</h1><h2>Description</h2>"
            "<p>Our team is looking for an engineer to own the tooling designers rely on.</p>"
            "<p>RESPONSIBILITIES</p><ul><li>You will maintain editor tools for authoring.</li></ul>"
            "<p>REQUIREMENTS</p><ul><li>Experience with C++ in production game engines.</li>"
            "<li>Experience in debugging complex interactive systems and tools.</li></ul>"
            "<p>WHAT THEY OFFER</p><ul><li>Full-time remote employment with flexible hours.</li>"
            "<li>Residents of Finland only. No visa sponsorship.</li></ul>"
            "<p>ABOUT THE COMPANY</p><p>The studio was founded by veterans of larger teams.</p>"
            "</main>"
        )
        for label in ("Description", "Job description", "Overview", "Описание вакансии"):
            with self.subTest(label=label):
                page = extract_job_page(
                    "https://example.org/opportunity/42", body.replace("Description", label)
                )
                self.assertEqual(len(page.jobs), 1)
                self.assertEqual(page.jobs[0].title, "Senior tools engineer")
                self.assertIn("No visa sponsorship.", page.jobs[0].text)

    def test_two_roles_with_their_own_description_sections_stay_ambiguous(self):
        role = (
            "<h2>{}</h2><h3>Description</h3>"
            "<p>You will maintain editor tools for authoring and profile build pipelines.</p>"
            "<h3>Requirements</h3><p>Experience with C++ in production game engines required.</p>"
        )
        body = (
            "<main><h1>Open roles at our studio</h1>"
            + role.format("Tools engineer")
            + role.format("Network programmer")
            + "<p>Full-time remote work within eligible countries only.</p></main>"
        )
        with self.assertRaises(PageError) as caught:
            extract_job_page("https://example.org/opportunity/42", body)
        self.assertEqual(caught.exception.code, "ambiguous_job")

    def test_corpus_refusals_are_not_reclassified_as_shells(self):
        from pathlib import Path

        root = Path(__file__).parents[1] / "fixtures" / "retrieval_reliability"
        for case in json.loads((root / "manifest.json").read_text()):
            if case["role"]:
                continue
            with self.subTest(case=case["file"]):
                try:
                    extract_job_page(case["url"], (root / case["file"]).read_text())
                except PageError as error:
                    self.assertNotIn(error.code, {"render_required", "unsupported_extraction"})

    def test_regional_anchor_canonical_discovery_and_deduplication(self):
        from urllib.parse import quote

        raw = "https://fi.linkedin.com/jobs/view/gameplay-engineer-4484866552?trk=post"
        wrapper = "https://uk.linkedin.com/redir/redirect?url=" + quote(raw, safe="")
        links = f'<a href="{raw}">See details</a><a href="{wrapper}">Apply</a>'
        page = extract_job_page(POST, card(extra=links))
        self.assertEqual(page.jobs, ())
        self.assertEqual(page.candidate_links, ("https://www.linkedin.com/jobs/view/4484866552",))

    def test_known_shortlink_handoff_does_not_require_apply_anchor_word(self):
        page = extract_job_page(
            POST, card(extra='<a href="https://lnkd.in/p/synthetic">Details</a>')
        )
        self.assertEqual(page.jobs, ())
        self.assertEqual(page.candidate_links, ("https://lnkd.in/p/synthetic",))


class RetrievalReviewRegressionTests(unittest.TestCase):
    def test_captured_section_phrasings_are_sections_at_any_heading_level(self):
        from job_watcher.web_reader.readable_pages import group_heading

        for label in (
            "What You'll Be Doing",
            "What You Have",
            "Would Be Nice if You Also Have",
            "Where You'll Be",
            "What You Will Be Doing",
            "What You Bring",
            "Nice to Have",
            "Where You Will Be",
        ):
            with self.subTest(label=label):
                self.assertTrue(group_heading(label))
        for label in ("Audio designer", "Client programmer", "Hiring an audio designer"):
            self.assertFalse(group_heading(label))

    def test_synthetic_saved_heading_shape_retains_whole_job(self):
        from pathlib import Path
        from job_watcher.web_reader import readable_pages
        from job_watcher.web_reader.job_pages import _HTML

        body = (
            Path(__file__).parents[1] / "fixtures/retrieval_reliability/captured_heading_shape.html"
        ).read_text()
        for level in ("h1", "h2", "h3"):
            shaped = body.replace('<h1 class="section">', f'<{level} class="section">').replace(
                "</h1><!--section-->", f"</{level}>"
            )
            with self.subTest(level=level):
                job = extract_job_page("https://studio.example/opportunities/42", shaped).jobs[0]
                self.assertEqual(job.title, "Cooperative tools engineer")
                self.assertEqual(
                    job.text, readable_pages.clean(readable_pages.readable_text(_HTML(shaped).root))
                )
                for restriction in (
                    "Lakeside – onsite – FullTime",
                    "Residents of Finland only.",
                    "No visa sponsorship.",
                    "Compensation EUR 60000–80000.",
                ):
                    self.assertIn(restriction, job.text)

    def test_asymmetric_sibling_roles_refused_before_distinct_leaf_bypass(self):
        from pathlib import Path

        body = (
            Path(__file__).parents[1] / "fixtures/retrieval_reliability/multi_h1.html"
        ).read_text()
        first = body.replace("<main>", "<article>", 1).replace("</main>", "</article>")
        for heading in ("h1", "h2"):
            second = f"<article><{heading}>Audio designer</{heading}><p>You will create sound.</p><p>You have audio production experience.</p><p>We offer full-time employment.</p></article>"
            with self.subTest(heading=heading):
                with self.assertRaises(PageError) as caught:
                    extract_job_page(
                        "https://studio.example/opportunities/42",
                        "<main>" + first + second + "</main>",
                    )
                self.assertEqual(caught.exception.code, "ambiguous_job")
