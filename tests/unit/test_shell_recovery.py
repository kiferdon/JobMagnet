"""Synthetic JavaScript-shell classification and exact-data recovery boundaries.

Fixtures are structure-only: mount nodes, bundle references and synthetic text.
No captured vacancy text or public page bodies are retained here.
"""

import json
import unittest

from job_watcher.web_reader.job_adapters import extract_public_api, public_api_request
from job_watcher.web_reader.job_pages import PageError, extract_job_page

URL = "https://studio.example/job/open/dev/engine-programmer"
DETAIL = "https://studio.example/jobs/engine-programmer"

SYNTHETIC_DESCRIPTION = (
    "<h1>Engine Programmer</h1>"
    "<p>Join a synthetic studio building tools for future game releases.</p>"
    "<h2>Responsibilities</h2><p>You will build engine systems and profile runtime code paths.</p>"
    "<h2>Requirements</h2><p>Experience with C++ and careful written design reviews required.</p>"
    "<h2>Conditions</h2><p>Full-time remote work within eligible countries only. No visa sponsorship.</p>"
)


def page(head="", body="", *, lang="en"):
    return (
        f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
        f"<title>Studio</title>{head}</head><body>{body}</body></html>"
    )


# Mount node plus deferred bundles (the Playrix-like observed structure).
APPLICATION_SHELL = page(
    '<meta name="fragment" content="!"><base href="/">'
    '<link href="/build/style.css" rel="stylesheet">',
    '<noscript><iframe src="https://tags.example/ns.html"></iframe></noscript>'
    "<script>window.prerenderReady = false;</script>"
    '<div id="application"></div>'
    '<script defer="defer" src="/build/vendors.js"></script>'
    '<script defer="defer" src="/build/bundle.js"></script>',
)
# Custom-element root with module bundles (the Mellow-like observed structure).
ELEMENT_SHELL = page(
    "<script>var isIframe = false; window.dataLayer = window.dataLayer || [];</script>",
    "<app-root></app-root>"
    '<link rel="modulepreload" href="chunk-a.js">'
    '<script src="polyfills.js" type="module"></script>'
    '<script src="main.js" type="module"></script>',
)


def state_script(value, *, size=1600):
    """Substantive application state in a field layout no adapter supports."""
    data = {
        "route": {"slug": "engine-programmer"},
        "entities": {"vacancy": {"body": value, "padding": "x" * size}},
    }
    return "<script>window.__INITIAL_STATE__ = " + json.dumps(data) + ";</script>"


class ShellClassificationTests(unittest.TestCase):
    def code(self, body, url=URL, mime="text/html"):
        with self.assertRaises(PageError) as caught:
            extract_job_page(url, body, mime)
        return caught.exception.code

    def test_application_mount_shell_with_bundles_is_render_required(self):
        self.assertEqual(self.code(APPLICATION_SHELL), "render_required")
        self.assertEqual(self.code(APPLICATION_SHELL.encode()), "render_required")

    def test_custom_element_root_with_module_bundles_is_render_required(self):
        self.assertEqual(self.code(ELEMENT_SHELL), "render_required")

    def test_loading_text_and_noscript_notice_still_identify_a_shell(self):
        body = page(
            body='<div id="root"><span>Loading…</span></div>'
            "<noscript>You need to enable JavaScript to run this app.</noscript>"
            '<script src="/static/js/main.js"></script>'
        )
        self.assertEqual(self.code(body), "render_required")

    def test_client_fetched_framework_shell_with_minimal_props_is_render_required(self):
        props = {"props": {"pageProps": {}}, "page": "/job/[slug]", "query": {}}
        body = page(
            body='<div id="__next"></div>'
            '<script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(props)
            + '</script><script src="/_next/static/chunks/main.js"></script>'
        )
        self.assertEqual(self.code(body), "render_required")

    def test_unknown_embedded_description_fields_are_unsupported_not_extracted(self):
        body = page(
            state_script("Synthetic duties text that must not be recovered."),
            '<div id="app"></div><script src="/app.js"></script>',
        )
        with self.assertRaises(PageError) as caught:
            extract_job_page(URL, body)
        self.assertEqual(caught.exception.code, "unsupported_extraction")

    def test_embedded_next_data_on_unsupported_host_is_not_a_generic_selector(self):
        data = {
            "props": {
                "pageProps": {
                    "job": {
                        "title": "Engine Programmer",
                        "description": "<p>Synthetic description.</p>" + "x" * 1600,
                    }
                }
            }
        }
        body = page(
            body='<div id="__next"></div><script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(data)
            + "</script>"
        )
        self.assertEqual(self.code(body), "unsupported_extraction")

    def test_malformed_large_state_is_unsupported_and_malformed_jsonld_is_ignored(self):
        broken = '<script id="__NEXT_DATA__" type="application/json">{"props": ' + "x" * 1600
        self.assertEqual(
            self.code(page(body='<div id="__next"></div>' + broken + "</script>")),
            "unsupported_extraction",
        )
        malformed = '<script type="application/ld+json">{"@type": "JobPosting",</script>'
        self.assertEqual(
            self.code(APPLICATION_SHELL.replace("</head>", malformed + "</head>")),
            "render_required",
        )

    def test_login_and_challenge_shells_keep_their_access_codes(self):
        login = page(
            body='<div id="app"><form><input type="password" name="secret"></form></div>'
            '<script src="/app.js"></script>'
        )
        self.assertEqual(self.code(login), "login_required")
        challenge = APPLICATION_SHELL.replace(
            "<title>Studio</title>", "<title>Just a moment...</title>"
        )
        self.assertEqual(self.code(challenge), "challenge_required")

    def test_pages_without_explicit_shell_signature_stay_missing_description(self):
        for label, body in (
            ("plain", page(body="<h1>Welcome</h1><p>About our studio.</p>")),
            ("empty", page()),
            ("mount_without_bundle", page(body='<div id="app"></div>')),
            ("bundle_without_mount", page(body='<p>Hello.</p><script src="/a.js"></script>')),
            (
                "substantive_ssr_text",
                page(
                    body='<div id="app"><main><h1>Studio news</h1>'
                    + "<p>Our studio shipped a synthetic update for players this week.</p>" * 8
                    + '</main></div><script src="/app.js"></script>'
                ),
            ),
        ):
            with self.subTest(label=label):
                self.assertEqual(self.code(body), "missing_description")

    def test_server_rendered_complete_description_wins_over_shell_markers(self):
        body = page(
            body='<div id="app"><main>'
            + SYNTHETIC_DESCRIPTION
            + "</main></div>"
            + '<script src="/app.js"></script>'
            + state_script("Unused state.")
        )
        result = extract_job_page(URL, body)
        self.assertEqual(len(result.jobs), 1)
        self.assertEqual(result.jobs[0].source_kind, "generic_html")
        self.assertIn("No visa sponsorship.", result.jobs[0].text)

    def test_structured_exact_job_precedes_shell_classification(self):
        posting = {
            "@type": "JobPosting",
            "url": URL,
            "title": "Engine Programmer",
            "description": "<p>Synthetic structured description.</p>",
        }
        body = APPLICATION_SHELL.replace(
            "</head>",
            '<script type="application/ld+json">' + json.dumps(posting) + "</script></head>",
        )
        result = extract_job_page(URL, body)
        self.assertEqual(result.jobs[0].text, "Synthetic structured description.")
        self.assertEqual(result.jobs[0].source_kind, "jsonld")

    def with_jsonld(self, value):
        return APPLICATION_SHELL.replace(
            "</head>",
            '<script type="application/ld+json">' + json.dumps(value) + "</script></head>",
        )

    def test_identity_refusals_precede_shell_classification(self):
        other_locale = {
            "@type": "JobPosting",
            "url": "https://studio.example/ru/jobs/engine-programmer",
            "description": "<p>Synthetic other-locale description.</p>",
        }
        missing = {"@type": "JobPosting", "url": DETAIL, "title": "Engine Programmer"}
        for label, value, code in (
            ("other_locale", other_locale, "missing_description"),
            ("other_id", {**other_locale, "url": DETAIL + "-2"}, "missing_description"),
            ("query_variant", {**other_locale, "url": DETAIL + "?lang=ru"}, "missing_description"),
            ("no_description", missing, "missing_description"),
            (
                "ambiguous",
                [{**other_locale, "url": DETAIL}, {**missing, "description": "B"}],
                "ambiguous_job",
            ),
        ):
            with self.subTest(label=label):
                self.assertEqual(self.code(self.with_jsonld(value), DETAIL), code)

    def test_other_identity_on_non_detail_shell_is_only_a_separate_candidate(self):
        posting = {
            "@type": "JobPosting",
            "url": URL + "?lang=ru",
            "description": "<p>Synthetic localized description.</p>",
        }
        result = extract_job_page(URL, self.with_jsonld(posting))
        self.assertEqual((result.jobs, result.candidate_links), ((), (URL + "?lang=ru",)))

    def test_unavailable_continuation_in_shell_keeps_named_refusal(self):
        body = page(
            body='<div id="app"><main><h1>Engine Programmer</h1>'
            "<p>This is only a preview. The rest of the job description is available after login.</p>"
            '</main></div><script src="/app.js"></script>'
        )
        self.assertEqual(self.code(body), "missing_description")

    def test_json_document_without_job_posting_is_unsupported_extraction(self):
        for value in ({"data": {"vacancy": {"body": "Synthetic"}}}, [{"@type": "Organization"}]):
            with self.subTest(value=value):
                self.assertEqual(
                    self.code(json.dumps(value), mime="application/json"),
                    "unsupported_extraction",
                )
        missing = {"@type": "JobPosting", "url": URL, "title": "Engine Programmer"}
        self.assertEqual(
            self.code(json.dumps(missing), mime="application/json"), "missing_description"
        )


class ExactShellDataRecoveryTests(unittest.TestCase):
    """No exact public data source is evidenced for observed shells (Task 4)."""

    def test_shell_hosts_have_no_guessed_public_endpoint(self):
        for url in (
            "https://radar.mellow.io/share/project/01a1f11e-0000-7000-8000-000000000000",
            "https://aiscout.mellow.io/project/01a1f11e-0000-7000-8000-000000000000",
            URL,
        ):
            with self.subTest(url=url):
                self.assertIsNone(public_api_request(url))
                with self.assertRaises(PageError) as caught:
                    extract_public_api(url, {"id": "x", "description": "Synthetic"})
                self.assertEqual(caught.exception.code, "unsupported_source")

    def test_page_declared_snapshot_variant_is_still_classified_as_a_shell(self):
        # The declared AJAX-crawling snapshot returned the identical shell when
        # checked; such a body must never be treated as the rendered page.
        with self.assertRaises(PageError) as caught:
            extract_job_page(URL + "?_escaped_fragment_=", APPLICATION_SHELL)
        self.assertEqual(caught.exception.code, "render_required")


if __name__ == "__main__":
    unittest.main()
