from datetime import UTC, datetime
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest

from job_watcher.domain.job_card import extract_job_card
from job_watcher.matcher.feed import _card
from job_watcher.telegram_bot.rendering import render_live_notification, render_notification
from tests.live_helpers import make_live_evaluation


def source_preview():
    text = (
        "#jobs\n\nExampleCo\nАрхитектор программного обеспечения (Embedded)\n"
        "Формат работы: удалённо или гибрид или офис"
    )
    return dict(
        content_key="https://jobs.example.test/synthetic/42",
        content_sha256="a" * 64,
        extractor_version="job-card-v1",
        **extract_job_card(text),
    )


def evaluation_with_preview(**facts_changes):
    base = make_live_evaluation()
    facts = base.facts.model_copy(
        update={
            "role": None,
            "company": None,
            "work_arrangement": None,
            "hiring_countries": ["PT"],
            **facts_changes,
        }
    )
    preview = source_preview()
    return SimpleNamespace(
        **{**base.__dict__, "facts": facts, "preview": SimpleNamespace(**preview)}
    )


def feed_row(evaluation):
    return (
        "00000000-0000-0000-0000-000000000001",
        datetime(2026, 11, 10, tzinfo=UTC),
        ["synthetic-source"],
        1,
        "#jobs",
        evaluation,
        1,
        {},
        "scored",
        1,
    )


class JobCardRenderingTests(unittest.TestCase):
    def test_filter_reason_is_shown_only_for_filtered_states(self):
        row = feed_row({})
        screened = row[:8] + ("screened_out", 1, "jev_low_score")
        self.assertEqual("jev_low_score", _card(screened)[0]["processing_reason"])
        scored = row + ("publication_admitted",)
        self.assertIsNone(_card(scored)[0]["processing_reason"])
        self.assertIsNone(_card(row)[0]["processing_reason"])

    def test_exact_stated_compensation_is_visible_even_without_structured_pay(self):
        value = evaluation_with_preview(compensation=None)
        value.preview.compensation = extract_job_card("Зарплата: 40 000–60 000 (на руки)")[
            "compensation"
        ]
        body = render_live_notification(value, "Asia/Yekaterinburg")
        self.assertIn("<b>Stated compensation</b>", body)
        self.assertIn("40 000–60 000 (на руки)", body)
        self.assertNotIn("RUB", body)
        self.assertNotIn("month", body)
        self.assertIn("Stated compensation: 40 000–60 000 (на руки)", render_notification(value))

    def test_unnamed_employer_is_omitted_instead_of_labelled_unknown(self):
        value = evaluation_with_preview()
        value.preview.company = None
        value.preview.role = None
        body = render_live_notification(value, "Asia/Yekaterinburg")
        self.assertNotIn("Unknown", body)
        self.assertTrue(body.startswith("<b>Untitled vacancy</b>\n📍 "))
        self.assertTrue(render_notification(value).startswith("Untitled vacancy\n"))

    def test_absent_compensation_quote_does_not_add_a_pay_heading(self):
        body = render_live_notification(evaluation_with_preview(), "Asia/Yekaterinburg")
        self.assertNotIn("Stated compensation", body)

    def test_untrusted_compensation_quote_is_escaped_in_html(self):
        value = evaluation_with_preview(compensation=None)
        value.preview.compensation = {
            "value": "40 000 <script>pay</script> & bonus",
            "start": 0,
            "end": 42,
        }
        body = render_live_notification(value, "Asia/Yekaterinburg")
        self.assertIn("40 000 &lt;script&gt;pay&lt;/script&gt; &amp; bonus", body)
        self.assertNotIn("<script>", body)

    def test_plain_notification_also_exposes_all_preview_work_options(self):
        body = render_notification(evaluation_with_preview())
        self.assertIn("ExampleCo: Архитектор программного обеспечения (Embedded)", body)
        self.assertIn("Remote / Hybrid / On-site · Portugal", body)

    def test_source_preview_fills_unknown_card_fields_and_keeps_all_work_options(self):
        body = render_live_notification(evaluation_with_preview(), "Asia/Yekaterinburg")
        self.assertIn("<b>Архитектор программного обеспечения (Embedded)</b>", body)
        self.assertIn("<b>ExampleCo</b>", body)
        self.assertIn("Remote / Hybrid / On-site · Portugal", body)
        self.assertNotIn("Worldwide", body)

    def test_preview_company_never_links_to_different_facts_employer(self):
        value = evaluation_with_preview(
            company="OtherCo", company_website_url="https://other.example.test"
        )
        body = render_live_notification(value, "Asia/Yekaterinburg")
        self.assertIn("<b>ExampleCo</b>", body)
        self.assertNotIn('href="https://other.example.test"', body)

    def test_same_preview_company_keeps_existing_verified_company_link(self):
        value = evaluation_with_preview(
            company="ExampleCo", company_website_url="https://company.example.test"
        )
        body = render_live_notification(value, "Asia/Yekaterinburg")
        self.assertIn('<a href="https://company.example.test">ExampleCo</a>', body)

    def test_explicit_application_url_stays_the_view_vacancy_target(self):
        value = evaluation_with_preview()
        value.application_url = "https://jobs.example.test/direct/42"
        value.publication_urls = ["https://t.me/synthetic/12"]
        body = render_live_notification(value, "Asia/Yekaterinburg")
        self.assertIn('href="https://jobs.example.test/direct/42">View vacancy', body)

    def test_nullable_preview_fields_fall_back_to_legacy_facts(self):
        value = evaluation_with_preview(
            role="Legacy Engineer", company="LegacyCo", work_arrangement="remote"
        )
        value.preview = SimpleNamespace(role=None, company=None, work_arrangements=[])
        body = render_live_notification(value, "Asia/Yekaterinburg")
        self.assertIn("<b>Legacy Engineer</b>", body)
        self.assertIn("<b>LegacyCo</b>", body)
        self.assertIn("Remote · Portugal", body)

    def test_feed_summary_exposes_source_projection_without_replacing_matching_facts(self):
        evaluation = {
            "facts": {"role": None, "company": "OtherCo"},
            "preview": source_preview(),
            "profile_results": [],
        }
        card, _ = _card(feed_row(evaluation))
        self.assertEqual(card["role"], "Архитектор программного обеспечения (Embedded)")
        self.assertEqual(card["company"], "ExampleCo")
        self.assertEqual(card["work_arrangements"], ["remote", "hybrid", "on_site"])
        self.assertEqual(card["display_preview"], evaluation["preview"])
        self.assertEqual(evaluation["facts"], {"role": None, "company": "OtherCo"})

    def test_feed_without_preview_keeps_legacy_names(self):
        card, _ = _card(feed_row({"facts": {"role": "Legacy Engineer", "company": "LegacyCo"}}))
        self.assertEqual(card["role"], "Legacy Engineer")
        self.assertEqual(card["company"], "LegacyCo")

    @unittest.skipUnless(shutil.which("node"), "Node is required for dashboard behavior")
    def test_dashboard_displays_preview_evidence_separately_from_original_facts(self):
        evaluation = {
            "facts": {"role": "Original role", "company": "Original company"},
            "preview": source_preview(),
            "profile_results": [],
        }
        item, _ = _card(feed_row(evaluation))
        item.update(evaluation=evaluation, publications=[{"text": "Synthetic source text"}])
        script = r"""
const fs=require('fs'), vm=require('vm');
class Element {
  constructor(tag='div'){this.tag=tag;this.children=[];this.dataset={};this.classList={remove(){},add(){},toggle(){}};}
  append(...values){this.children.push(...values);}
  replaceChildren(...values){this.children=values;this.textContent='';}
  addEventListener(){} setAttribute(){}
}
const elements=new Map();
const document={getElementById(id){if(!elements.has(id))elements.set(id,new Element());return elements.get(id);},
  createElement(tag){return new Element(tag);},createTextNode(text){return {textContent:text};},querySelectorAll(){return [];}};
const context=vm.createContext({document,URL,URLSearchParams,location:{search:'',hash:''},
  fetch:()=>new Promise(()=>{}),setInterval(){},setTimeout(){},clearTimeout(){},console});
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),context);
const item=JSON.parse(process.argv[2]);context.item=item;
function text(e){return [e.textContent||'',...(e.children||[]).map(text)].join('\n');}
(async()=>{
 vm.runInContext('renderFeed({items:[item],total:1})',context);
 context.fetch=async()=>({status:200,ok:true,json:async()=>item});
 await vm.runInContext('loadDetail(item.id)',context);
 console.log(JSON.stringify({feed:text(elements.get('feed')),detail:text(elements.get('detail-content'))}));
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
        result = subprocess.run(
            [
                "node",
                "-e",
                script,
                str(Path("src/job_watcher/dashboard/static/app.js")),
                json.dumps(item),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        rendered = json.loads(result.stdout)
        self.assertIn("Remote / Hybrid / On-site", rendered["feed"])
        self.assertIn("Source display metadata", rendered["detail"])
        self.assertIn("https://jobs.example.test/synthetic/42", rendered["detail"])
        role = evaluation["preview"]["role"]
        self.assertIn(f"{role['start']}–{role['end']}", rendered["detail"])
        self.assertIn("Original role", rendered["detail"])
        self.assertIn("Original company", rendered["detail"])
