"""Offline retrieval evaluator: separate measurements, hard failures, privacy."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest

from job_watcher.web_reader.job_pages import JobPage, PageError, ParsedJob, extract_job_page

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "evaluate_retrieval.py"
CORPUS = ROOT / "tests" / "fixtures" / "retrieval_reliability"


def load_evaluator():
    spec = importlib.util.spec_from_file_location("evaluate_retrieval", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


evaluator = load_evaluator()


class SyntheticCorpusEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads((CORPUS / "manifest.json").read_text())
        self.report = evaluator.evaluate(CORPUS)

    def test_frozen_corpus_has_no_false_acceptance(self):
        self.assertTrue(self.report["passed"], self.report["hard_failures"])
        self.assertEqual(self.report["hard_failures"], [])

    def test_denominators_follow_manifest_labels_per_split(self):
        extraction = self.report["synthetic"]["extraction"]
        self.assertEqual(set(extraction), {"train", "held_out"})
        for split, summary in extraction.items():
            cases = [c for c in self.manifest if c["split"] == split]
            positives = [c for c in cases if c["role"]]
            with self.subTest(split=split):
                self.assertEqual(summary["cases"], len(cases))
                self.assertEqual(summary["recall"]["denominator"], len(positives))
                self.assertEqual(summary["labeled_negative"], len(cases) - len(positives))
                self.assertEqual(
                    summary["seeded_restrictions_retained"]["denominator"],
                    sum(len(c["retained_restrictions"]) for c in positives),
                )
                self.assertEqual(summary["false_acceptances"], 0)

    def test_discovery_is_measured_separately_for_both_splits(self):
        discovery = self.report["synthetic"]["discovery"]
        self.assertEqual(set(discovery), {"train", "held_out"})
        for summary in discovery.values():
            self.assertEqual(summary["identity_false_acceptances"], 0)
            self.assertGreater(summary["recall"]["denominator"], 0)
        names = [c["case"] for c in self.report["synthetic"]["discovery_cases"]]
        self.assertEqual(len(names), len(set(names)))

    def test_evaluation_does_not_modify_manifest(self):
        before = (CORPUS / "manifest.json").read_bytes()
        evaluator.evaluate(CORPUS)
        self.assertEqual((CORPUS / "manifest.json").read_bytes(), before)


class FalseAcceptanceTests(unittest.TestCase):
    def accepting(self, text="Role.\nResidents of Finland only.", url=None, jobs=1, links=()):
        def extract(page_url, body, content_type="text/html"):
            job = ParsedJob(url=url or page_url, text=text, source_kind="generic_html")
            return JobPage(jobs=(job,) * jobs, candidate_links=tuple(links))

        return extract

    def case(self, **values):
        return {
            "file": "x.html",
            "url": "https://studio.example/opportunities/42",
            "split": "held_out",
            **values,
        }

    def test_negative_acceptance_is_a_hard_failure(self):
        record = evaluator.extraction_case(self.case(role=False), b"<p></p>", self.accepting())
        self.assertEqual(record["result"], "false_acceptance")
        self.assertIn("accepted_negative", record["failures"])

    def test_omitted_seeded_restriction_wrong_identity_and_merged_roles_fail(self):
        positive = self.case(role=True, retained_restrictions=["No visa sponsorship."])
        omitted = evaluator.extraction_case(positive, b"", self.accepting())
        self.assertIn("omitted_seeded_restriction", omitted["failures"])
        other = evaluator.extraction_case(
            positive,
            b"",
            self.accepting("No visa sponsorship.", url="https://studio.example/opportunities/43"),
        )
        self.assertIn("wrong_identity", other["failures"])
        merged = evaluator.extraction_case(
            positive, b"", self.accepting("No visa sponsorship.", jobs=2)
        )
        self.assertIn("merged_or_multiple_roles", merged["failures"])

    def test_refused_positive_is_recall_miss_not_false_acceptance(self):
        def refuse(url, body, content_type="text/html"):
            raise PageError("missing_description")

        record = evaluator.extraction_case(self.case(role=True), b"", refuse)
        self.assertEqual(record["result"], "missed")
        self.assertEqual(record["refusal"], "missing_description")
        summary = evaluator.summarize_extraction([record])["held_out"]
        self.assertEqual(summary["recall"], {"numerator": 0, "denominator": 1, "value": 0.0})
        self.assertEqual(summary["precision"]["denominator"], 0)
        self.assertIsNone(summary["precision"]["value"])

    def test_unlabeled_discovered_link_is_identity_false_acceptance(self):
        case = evaluator.discovery_cases()[0]

        def extra(url, body, content_type="text/html"):
            page = extract_job_page(url, body, content_type)
            return JobPage(
                jobs=(),
                candidate_links=page.candidate_links + ("https://www.linkedin.com/jobs/view/1",),
                discovery=page.discovery,
            )

        record = evaluator.discovery_case(case, case["html"], extra)
        self.assertEqual(record["false_positive"], 1)
        self.assertIn("unlabeled_link_admitted", record["failures"])

    def test_discovery_page_never_supplies_a_description(self):
        case = {**evaluator.discovery_cases()[1], "links_only": True}
        record = evaluator.discovery_case(
            case, case["html"], self.accepting(links=case["expected_links"])
        )
        self.assertIn("description_from_discovery_page", record["failures"])

    def test_main_exits_nonzero_on_false_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            corpus = Path(directory) / "corpus"
            shutil.copytree(CORPUS, corpus)
            manifest = json.loads((corpus / "manifest.json").read_text())
            negative = next(c for c in manifest if not c["role"])
            # Mislabel a page that really is a complete role as a negative.
            positive = next(c for c in manifest if c["role"])
            negative["file"] = positive["file"]
            (corpus / "manifest.json").write_text(json.dumps(manifest))
            output = Path(directory) / "evaluation.json"
            with contextlib.redirect_stdout(io.StringIO()):
                code = evaluator.main(["--corpus", str(corpus), "--output", str(output)])
            self.assertEqual(code, 1)
            report = json.loads(output.read_text())
            self.assertFalse(report["passed"])
            self.assertTrue(any("accepted_negative" in x for x in report["hard_failures"]))

    def test_invalid_input_exits_two(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "manifest.json").write_text('[{"file": "../x.html", "url": "u"}]')
            with contextlib.redirect_stderr(io.StringIO()):
                code = evaluator.main(
                    ["--corpus", directory, "--output", str(Path(directory, "out.json"))]
                )
            self.assertEqual(code, 2)


class CaptureEvaluationTests(unittest.TestCase):
    SECRET = "Sentinel restricted page sentence that must never be printed"

    def test_captures_are_labeled_privately_and_bodies_never_emitted(self):
        body = (
            (CORPUS / "multi_h1.html")
            .read_text()
            .replace("</main>", f"<p>{self.SECRET}.</p></main>", 1)
        )
        with tempfile.TemporaryDirectory() as directory:
            captures = Path(directory) / "captures"
            captures.mkdir()
            (captures / "page.html").write_text(body)
            (captures / "shell.html").write_text(
                '<div id="app"></div><script src="/build/app.js"></script>'
            )
            labels = [
                {
                    "file": "page.html",
                    "url": "https://studio.example/opportunities/42",
                    "role": True,
                    "retained_restrictions": ["No visa sponsorship."],
                    "expected_links": [],
                },
                {
                    "file": "shell.html",
                    "url": "https://studio.example/opportunities/42",
                    "role": False,
                    "expected_refusals": ["render_required"],
                },
            ]
            (captures / "retrieval-labels.json").write_text(json.dumps(labels))
            output = Path(directory) / "evaluation.json"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = evaluator.main(["--captures", str(captures), "--output", str(output)])
            self.assertEqual(code, 0)
            written = output.read_text()
            self.assertNotIn("Sentinel", written)
            self.assertNotIn("Sentinel", stdout.getvalue())
            self.assertEqual(stat.S_IMODE(os.stat(output).st_mode), 0o600)
            report = json.loads(written)
            summary = report["captures"]["extraction"]["capture"]
            self.assertEqual(summary["complete_single_role"], 1)
            self.assertEqual(summary["correct_refusals"], 1)
            self.assertEqual(summary["refusal_codes"], {"render_required": 1})
            self.assertEqual(summary["refusal_code_mismatches"], 0)
            self.assertEqual(report["captures"]["discovery"]["capture"]["cases"], 1)


if __name__ == "__main__":
    unittest.main()
