"""Synthetic identity-bound comment discovery; no network or personal text."""

import unittest

from job_watcher.web_reader.job_pages import extract_job_page

POST = "https://www.linkedin.com/feed/update/urn:li:activity:123"
JOB = "https://careers.example.test/jobs/engineer"


def html(comments="", *, author="https://www.linkedin.com/in/owner", metadata=None, body=""):
    import json

    meta = {
        "@type": "SocialMediaPosting",
        "@id": "urn:li:activity:123",
        "author": {"url": metadata or author},
    }
    return (
        '<script type="application/ld+json">'
        + json.dumps(meta)
        + "</script>"
        + (
            '<article data-activity-urn="urn:li:activity:123">'
            f'<a class="base-main-card__actor" href="{author}">Example Author</a>'
            f'<div class="attributed-text-segment-list__content">{body}</div>{comments}</article>'
        )
    )


def comment(author="https://www.linkedin.com/in/owner", *, nested="", href=JOB):
    return (
        f'<article class="comment" data-comment-id="c1"><a class="comment__author" '
        f'href="{author}">Example Author</a><p><a href="{href}">Apply job</a></p>{nested}</article>'
    )


class LinkedinDiscoveryTests(unittest.TestCase):
    def test_sparse_post_with_a_clear_role_preserves_fragment_quality(self):
        for body in (
            "Looking for a FREELANCE SENIOR DESIGNER",
            "Freelance video editor wanted",
            "We’re Hiring Account Manager",
            "C++ SWE",
            "Looking for a freelance senior designer with campaign and brand experience.",
            "Freelance video editor wanted (short-form video)<br>Send us your portfolio.",
            "📍We’re Hiring Account Manager from China or Thailand.<br>"
            "🌟We are looking for an Account Manager who will improve customer engagement.",
        ):
            with self.subTest(body=body):
                page = extract_job_page(POST, html(body=body))
                self.assertEqual(len(page.jobs), 1)
                self.assertEqual(page.jobs[0].quality, "fragment")
                self.assertEqual(page.jobs[0].text, body.replace("<br>", "\n"))
                self.assertEqual(page.discovery.links, ())

    def test_sparse_post_does_not_invent_a_role_or_merge_roles(self):
        for body in (
            "Looking for feedback",
            "A product manager shares tips",
            "Hiring multiple roles: Senior Designer and Account Manager",
            "Hiring Senior Designer<br>Hiring Account Manager",
        ):
            with self.subTest(body=body):
                self.assertEqual(extract_job_page(POST, html(body=body)).jobs, ())

    def test_unrepresentable_href_marks_partial_instead_of_failing_retrieval(self):
        from urllib.parse import quote

        wrapped = "https://www.linkedin.com/redir/redirect?url=" + quote(JOB, safe="")
        for name, body in [
            ("long wrapper", html(body=f'<a href="{wrapped}&trk={"t" * 2100}">Apply job</a>')),
            ("space in wrapper", html(body=f'<a href="{wrapped}&trk=a b">Apply job</a>')),
            ("space in comment", html(comment(href=wrapped + "&trk=a b"))),
        ]:
            with self.subTest(name):
                page = extract_job_page(POST, body, "text/html")
                self.assertEqual(page.jobs, ())
                self.assertFalse(page.discovery.complete)

    def test_comment_marked_only_by_data_attribute_is_not_post_body(self):
        other = (
            '<div data-comment-urn="urn:li:comment:9"><a class="x-author" '
            'href="https://www.linkedin.com/in/other">Other</a>'
            f'<p><a href="{JOB}">Apply job</a></p></div>'
        )
        page = extract_job_page(POST, html(other), "text/html")
        self.assertEqual(page.candidate_links, ())
        self.assertEqual(page.discovery.links, ())

    def test_author_top_level_comment_link_is_links_only(self):
        page = extract_job_page(POST, html(comment()), "text/html")
        self.assertEqual(page.jobs, ())
        self.assertEqual(page.candidate_links, (JOB,))
        self.assertEqual(page.discovery.links[0].origin, "author_comment")
        self.assertEqual(page.discovery.links[0].comment_id, "c1")

    def test_same_display_name_and_nested_reply_do_not_establish_authorship(self):
        for comments in [
            comment("https://www.linkedin.com/in/other"),
            comment("https://www.linkedin.com/in/other", nested=comment()),
            comment("").replace('class="comment__author"', 'class="name"'),
        ]:
            with self.subTest(comments=comments):
                page = extract_job_page(POST, html(comments), "text/html")
                self.assertEqual(page.candidate_links, ())
                self.assertTrue(page.discovery.complete)

    def test_conflicting_metadata_never_admits_comment(self):
        page = extract_job_page(
            POST, html(comment(), metadata="https://www.linkedin.com/in/other"), "text/html"
        )
        self.assertEqual(page.candidate_links, ())

    def test_empty_and_bounded_observations_are_explicit(self):
        page = extract_job_page(POST, html(), "text/html")
        self.assertEqual(page.discovery.links, ())
        self.assertTrue(page.discovery.complete)
        page = extract_job_page(POST, html(comment() * 101), "text/html")
        self.assertFalse(page.discovery.complete)

    def test_body_and_comment_share_provenance_without_comment_prose(self):
        page = extract_job_page(
            POST, html(comment(), body=f'<a href="{JOB}">Apply job</a>'), "text/html"
        )
        self.assertEqual({x.origin for x in page.discovery.links}, {"post_body", "author_comment"})
        self.assertEqual(page.jobs, ())

    def test_regional_profile_locale_and_tracking_are_canonical_identity(self):
        page = extract_job_page(
            POST,
            html(
                comment("https://al.linkedin.com/in/owner/en?trk=public_post_comment"),
                metadata="https://al.linkedin.com/in/owner/en",
            ),
            "text/html",
        )
        self.assertEqual(page.candidate_links, (JOB,))

    def test_stable_author_identifier_is_sufficient_without_display_names(self):
        import json

        body = (
            '<script type="application/ld+json">'
            + json.dumps(
                {
                    "@type": "SocialMediaPosting",
                    "@id": "urn:li:activity:123",
                    "author": {"@id": "urn:li:person:owner"},
                }
            )
            + "</script>"
        )
        body += '<article data-activity-urn="urn:li:activity:123" data-author-urn="urn:li:person:owner">'
        body += (
            '<section class="comment" data-comment-id="1" data-author-urn="urn:li:person:owner"><a href="'
            + JOB
            + '">Apply job</a></section></article>'
        )
        self.assertEqual(extract_job_page(POST, body).candidate_links, (JOB,))

    def test_link_limit_marks_partial_and_unrelated_card_is_ignored(self):
        comments = "".join(
            comment(href=f"https://careers.example.test/jobs/{i}") for i in range(21)
        )
        page = extract_job_page(POST, html(comments))
        self.assertEqual(len(page.discovery.links), 20)
        self.assertFalse(page.discovery.complete)
        page = extract_job_page(
            POST,
            html()
            + '<section class="recommended">'
            + html(comment()).split("</script>", 1)[1].replace("activity:123", "activity:456")
            + "</section>",
        )
        self.assertEqual(page.candidate_links, ())
