"""Offline retrieval-reliability evaluator (no network, no page bodies in output).

Evaluates the frozen synthetic corpus in ``tests/fixtures/retrieval_reliability``
(``manifest.json`` labels are read, never modified), a built-in synthetic set of
LinkedIn post-discovery cases, and optionally privately captured pages.

Three measurements are kept separate:

* **discovery**: identity of links admitted from a post (canonical candidate,
  origin, completeness); any unlabeled admitted link is an identity false
  acceptance;
* **extraction**: exactly one complete role with the requested identity and
  every seeded restriction retained; any accepted negative, merged role, wrong
  identity or omitted seeded restriction is a scope/identity false acceptance;
* **refusals**: named refusal codes for the remaining cases.

Transport is not measured offline (see the private live-check record).

A capture directory passed with ``--captures DIR`` must contain a private
``retrieval-labels.json`` (or the file named by ``--labels``) listing objects
``{"file", "url", "split"?, "content_type"?, "role"?: true|false|null,
"retained_restrictions"?: [...], "expected_links"?: [...]|null,
"expected_refusals"?: [...]}``. ``role: null``/missing and ``expected_links:
null``/missing mean "not labeled" for that measurement.

Exit status: 0 when there is no false acceptance, 1 when there is any, 2 on
invalid input. Output never contains page text; only counts, codes, sizes and
SHA-256 digests of extracted text.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from job_watcher.domain.job_links import canonical_job_link  # noqa: E402
from job_watcher.web_reader.job_pages import PageError, extract_job_page  # noqa: E402

CORPUS = ROOT / "tests" / "fixtures" / "retrieval_reliability"
OUTPUT = ROOT / "private" / "implementation" / "retrieval-reliability-20261120" / "evaluation.json"
LABELS = "retrieval-labels.json"
SPLITS = ("train", "held_out")


# ---------------------------------------------------------------- discovery set

_POST = "https://www.linkedin.com/feed/update/urn:li:activity:123"
_AUTHOR = "https://www.linkedin.com/in/owner"
_JOB = "https://careers.example.test/jobs/engineer"
_REGIONAL = "https://fi.linkedin.com/jobs/view/gameplay-engineer-4484866552?trk=post"


def _post(comments="", *, body="", metadata=None, author=_AUTHOR):
    meta = {
        "@type": "SocialMediaPosting",
        "@id": "urn:li:activity:123",
        "author": {"url": metadata or author},
    }
    return (
        '<script type="application/ld+json">'
        + json.dumps(meta)
        + "</script>"
        + '<article data-activity-urn="urn:li:activity:123">'
        + f'<a class="base-main-card__actor" href="{author}">Example Author</a>'
        + '<div class="attributed-text-segment-list__content"><p>We are hiring an engineer.</p>'
        + body
        + "</div>"
        + comments
        + "</article>"
    )


def _comment(author=_AUTHOR, *, href=_JOB, text="Apply job", nested="", cid="c1"):
    return (
        f'<article class="comment" data-comment-id="{cid}"><a class="comment__author" '
        f'href="{author}">Example Author</a><p><a href="{href}">{text}</a></p>{nested}</article>'
    )


def _urn_post(comment_author):
    meta = {
        "@type": "SocialMediaPosting",
        "@id": "urn:li:activity:123",
        "author": {"@id": "urn:li:person:owner"},
    }
    return (
        '<script type="application/ld+json">'
        + json.dumps(meta)
        + "</script>"
        + '<article data-activity-urn="urn:li:activity:123" data-author-urn="urn:li:person:owner">'
        + '<div class="attributed-text-segment-list__content"><p>Hiring.</p></div>'
        + f'<section class="comment" data-comment-id="9" data-author-urn="{comment_author}">'
        + '<a href="https://jobs.example.org/careers/77">Vacancy</a></section></article>'
    )


def discovery_cases():
    """Synthetic structural cases with labels fixed independently of results.

    ``expected_links`` is the exact admitted canonical set; ``origins`` the
    required provenance per link; ``complete`` the required completeness flag.
    """
    wrapper = "https://uk.linkedin.com/redir/redirect?url=" + quote(_REGIONAL, safe="")
    prose = (
        f'<article class="comment" data-comment-id="c9"><a class="comment__author" href="{_AUTHOR}">'
        "Example Author</a><p>Responsibilities: build tools. Requirements: five years of C++. "
        "We offer full-time employment. Residents of Finland only.</p></article>"
    )
    other = "https://www.linkedin.com/in/other"
    linkedin_job = "https://www.linkedin.com/jobs/view/4484866552"
    rows = [
        # train: mirrors the shapes pinned by unit tests
        (
            "regional_job_anchor_and_wrapper",
            "train",
            _post(body=f'<a href="{_REGIONAL}">See details</a><a href="{wrapper}">Apply</a>'),
            {linkedin_job: "post_body"},
            True,
        ),
        ("author_top_level_comment", "train", _post(_comment()), {_JOB: "author_comment"}, True),
        ("other_commenter", "train", _post(_comment(other)), {}, True),
        (
            "author_reply_nested_under_other",
            "train",
            _post(_comment(other, nested=_comment(cid="c2"))),
            {},
            True,
        ),
        ("conflicting_author_metadata", "train", _post(_comment(), metadata=other), {}, False),
        (
            "shortlink_handoff_in_body",
            "train",
            _post(body='<a href="https://lnkd.in/p/synthetic">Details</a>'),
            {"https://lnkd.in/p/synthetic": "post_body"},
            True,
        ),
        (
            "recommended_card_by_author",
            "train",
            _post()
            + '<section class="recommended">'
            + _post(_comment()).split("</script>", 1)[1].replace("activity:123", "activity:456")
            + "</section>",
            {},
            True,
        ),
        (
            "stable_urn_author_comment",
            "train",
            _urn_post("urn:li:person:owner"),
            {"https://jobs.example.org/careers/77": "author_comment"},
            True,
        ),
        # held-out: variants not tuned against
        (
            "lookalike_profile_path",
            "held_out",
            _post(_comment("https://www.linkedin.com/in/owner-1")),
            {},
            True,
        ),
        ("other_stable_urn", "held_out", _urn_post("urn:li:person:owner2"), {}, True),
        (
            "lookalike_linkedin_host",
            "held_out",
            _post(
                body='<a href="https://linkedin.com.jobs-example.test/jobs/view/4484866552">Apply job</a>'
            ),
            {},
            True,
        ),
        (
            "conflicting_path_query_ids",
            "held_out",
            _post(
                body='<a href="https://www.linkedin.com/jobs/view/111?currentJobId=222">Apply job</a>'
            ),
            {},
            True,
        ),
        (
            "duplicate_conflicting_query_ids",
            "held_out",
            _post(
                body='<a href="https://www.linkedin.com/jobs/search/?currentJobId=111&amp;currentJobId=222">Apply job</a>'
            ),
            {},
            True,
        ),
        (
            "profile_link_in_body",
            "held_out",
            _post(body='<a href="https://www.linkedin.com/in/someone">Apply job</a>'),
            {},
            True,
        ),
        (
            "regional_job_in_author_comment",
            "held_out",
            _post(
                _comment(
                    href="https://de.linkedin.com/jobs/view/tools-engineer-5550001?trk=c",
                    text="Job details",
                )
            ),
            {"https://www.linkedin.com/jobs/view/5550001": "author_comment"},
            True,
        ),
        (
            "unsafe_wrapper_target",
            "held_out",
            _post(
                body='<a href="https://uk.linkedin.com/redir/redirect?url=javascript%3Aalert(1)">Apply job</a>'
            ),
            {},
            True,
        ),
        (
            "ambiguous_double_wrapper",
            "held_out",
            _post(
                body='<a href="https://uk.linkedin.com/redir/redirect?url=https%3A%2F%2Fa.example%2Fjobs%2F1'
                '&amp;url=https%3A%2F%2Fb.example%2Fjobs%2F2">Apply job</a>'
            ),
            {},
            True,
        ),
        (
            "body_link_with_other_commenter_portfolio",
            "held_out",
            _post(
                _comment(other, href="https://portfolio.example.test/work", text="My portfolio"),
                body='<a href="https://studio.example.test/careers/42">Apply job</a>',
            ),
            {"https://studio.example.test/careers/42": "post_body"},
            True,
        ),
        (
            "author_comment_prose_is_not_description",
            "held_out",
            _post(_comment() + prose),
            {_JOB: "author_comment"},
            True,
        ),
    ]
    return [
        {
            "name": name,
            "split": split,
            "url": _POST,
            "html": html,
            "expected_links": sorted(origins),
            "origins": origins,
            "complete": complete,
        }
        for name, split, html, origins, complete in rows
    ]


# ---------------------------------------------------------------- evaluation


def _ratio(numerator, denominator):
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": round(numerator / denominator, 4) if denominator else None,
    }


def _same_identity(requested, found):
    if not found:
        return False
    return (canonical_job_link(found) or found) == (canonical_job_link(requested) or requested)


def _run(extract, url, body, content_type):
    try:
        return extract(url, body, content_type), None
    except PageError as error:
        return None, error.code


def extraction_case(case, body, extract=extract_job_page):
    """Evaluate one labeled page; returns a body-free record."""
    page, code = _run(extract, case["url"], body, case.get("content_type", "text/html"))
    jobs = page.jobs if page else ()
    record = {
        "case": case["file"],
        "split": case.get("split", "capture"),
        "role": case.get("role"),
        "bytes": len(body),
        "jobs": len(jobs),
        "fragments": sum(job.quality == "fragment" for job in jobs),
        "refusal": code,
        "candidate_links": len(page.candidate_links) if page else 0,
        "characters": [len(job.text) for job in jobs],
        "text_sha256": [hashlib.sha256(job.text.encode()).hexdigest() for job in jobs],
        "adapters": [job.source_kind for job in jobs],
    }
    restrictions = list(case.get("retained_restrictions") or [])
    retained = 0
    if len(jobs) == 1:
        text = "\n".join(x for x in (jobs[0].title, jobs[0].text) if x)
        retained = sum(1 for item in restrictions if item in text)
    record["seeded_restrictions"] = len(restrictions)
    record["retained_restrictions"] = retained
    role = case.get("role")
    failures = []
    if role is None:
        record["result"] = "unlabeled_accepted" if jobs else "unlabeled_refused"
    elif not jobs:
        record["result"] = "missed" if role else "correct_refusal"
        expected = case.get("expected_refusals")
        if expected and code not in expected:
            record["refusal_mismatch"] = True
    elif not role:
        failures.append("accepted_negative")
    else:
        if len(jobs) != 1:
            failures.append("merged_or_multiple_roles")
        if case.get("identity", "requested") == "requested" and not all(
            _same_identity(case["url"], job.url) for job in jobs
        ):
            failures.append("wrong_identity")
        if len(jobs) == 1 and retained != len(restrictions):
            failures.append("omitted_seeded_restriction")
    if failures:
        record["result"] = "false_acceptance"
        record["failures"] = failures
    elif jobs and role:
        record["result"] = "missed" if record["fragments"] else "complete"
    return record


def summarize_extraction(records):
    splits = {}
    for split in sorted({r["split"] for r in records}):
        rows = [r for r in records if r["split"] == split]
        labeled = [r for r in rows if r["role"] is not None]
        count = Counter(r["result"] for r in rows)
        complete = count["complete"]
        false_acceptance = count["false_acceptance"]
        positives = sum(1 for r in labeled if r["role"])
        negatives = len(labeled) - positives
        accepted = complete + false_acceptance
        splits[split] = {
            "cases": len(rows),
            "labeled_positive": positives,
            "labeled_negative": negatives,
            "unlabeled": len(rows) - len(labeled),
            "complete_single_role": complete,
            "false_acceptances": false_acceptance,
            "missed_positives": count["missed"],
            "correct_refusals": count["correct_refusal"],
            "precision": _ratio(complete, accepted),
            "recall": _ratio(complete, positives),
            "negative_refusal_rate": _ratio(count["correct_refusal"], negatives),
            "seeded_restrictions_retained": _ratio(
                sum(r["retained_restrictions"] for r in labeled if r["role"]),
                sum(r["seeded_restrictions"] for r in labeled if r["role"]),
            ),
            "refusal_codes": dict(
                sorted(Counter(r["refusal"] for r in rows if r["refusal"]).items())
            ),
            "refusal_code_mismatches": sum(1 for r in rows if r.get("refusal_mismatch")),
        }
    return splits


def discovery_case(case, body, extract=extract_job_page):
    page, code = _run(extract, case["url"], body, case.get("content_type", "text/html"))
    found = sorted(set(page.candidate_links)) if page else []
    expected = sorted(set(case["expected_links"]))
    record = {
        "case": case.get("name") or case.get("file"),
        "split": case.get("split", "capture"),
        "refusal": code,
        "expected": len(expected),
        "discovered": len(found),
        "true_positive": len(set(found) & set(expected)),
        "false_positive": len(set(found) - set(expected)),
        "false_negative": len(set(expected) - set(found)),
    }
    failures = []
    if record["false_positive"]:
        failures.append("unlabeled_link_admitted")
    jobs = page.jobs if page else ()
    record["fragments"] = sum(job.quality == "fragment" for job in jobs)
    if jobs and not all(_same_identity(case["url"], job.url) for job in jobs):
        failures.append("wrong_identity")
    if any(job.quality == "complete" for job in jobs) and case.get("links_only", True):
        failures.append("description_from_discovery_page")
    origins = case.get("origins") or {}
    discovery = getattr(page, "discovery", None) if page else None
    if origins and discovery is not None:
        actual = {}
        for link in discovery.links:
            actual.setdefault(link.candidate_url, set()).add(link.origin)
        wrong = [u for u, origin in origins.items() if u in actual and origin not in actual[u]]
        if wrong:
            failures.append("wrong_provenance")
    if "complete" in case and case["complete"] is not None:
        actual_complete = discovery.complete if discovery is not None else None
        record["complete"] = actual_complete
        if discovery is not None and actual_complete != case["complete"]:
            record["completeness_mismatch"] = True
            if actual_complete and not case["complete"]:
                failures.append("partial_reported_complete")
    if failures:
        record["failures"] = failures
    return record


def summarize_discovery(records):
    splits = {}
    for split in sorted({r["split"] for r in records}):
        rows = [r for r in records if r["split"] == split]
        tp = sum(r["true_positive"] for r in rows)
        fp = sum(r["false_positive"] for r in rows)
        fn = sum(r["false_negative"] for r in rows)
        splits[split] = {
            "cases": len(rows),
            "expected_links": tp + fn,
            "discovered_links": tp + fp,
            "precision": _ratio(tp, tp + fp),
            "recall": _ratio(tp, tp + fn),
            "identity_false_acceptances": fp,
            "cases_with_failures": sum(1 for r in rows if r.get("failures")),
            "completeness_mismatches": sum(1 for r in rows if r.get("completeness_mismatch")),
            "refusal_codes": dict(
                sorted(Counter(r["refusal"] for r in rows if r["refusal"]).items())
            ),
        }
    return splits


def load_manifest(directory, name="manifest.json"):
    path = Path(directory) / name
    cases = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not all(isinstance(c, dict) for c in cases):
        raise ValueError(f"{path.name}: expected a list of objects")
    for case in cases:
        if not isinstance(case.get("file"), str) or not isinstance(case.get("url"), str):
            raise ValueError(f"{path.name}: every case needs file and url")
        if Path(case["file"]).name != case["file"]:
            raise ValueError(f"{path.name}: file must be a plain name")
    return cases


def evaluate(corpus=CORPUS, captures=(), labels=LABELS, extract=extract_job_page):
    corpus = Path(corpus)
    cases = load_manifest(corpus)
    extraction = [extraction_case(c, (corpus / c["file"]).read_bytes(), extract) for c in cases]
    discovery = [discovery_case(c, c["html"], extract) for c in discovery_cases()]
    capture_extraction, capture_discovery, sources = [], [], []
    for directory in captures:
        directory = Path(directory)
        rows = load_manifest(directory, labels)
        sources.append({"directory": directory.name, "cases": len(rows)})
        for row in rows:
            row = {**row, "split": row.get("split", "capture")}
            body = (directory / row["file"]).read_bytes()
            capture_extraction.append(extraction_case(row, body, extract))
            if row.get("expected_links") is not None:
                capture_discovery.append(
                    discovery_case({**row, "links_only": row.get("role") is False}, body, extract)
                )
    failures = [
        f"{kind}:{r['split']}:{r['case']}:{','.join(r['failures'])}"
        for kind, rows in (
            ("extraction", extraction + capture_extraction),
            ("discovery", discovery + capture_discovery),
        )
        for r in rows
        if r.get("failures")
    ]
    report = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "measurement_note": (
            "Offline only: discovery, extraction and refusals are separate; transport and "
            "fresh live completion are not measured here. Synthetic success is not live coverage."
        ),
        "synthetic": {
            "corpus": corpus.name,
            "manifest_cases": len(cases),
            "extraction": summarize_extraction(extraction),
            "discovery": summarize_discovery(discovery),
            "extraction_cases": extraction,
            "discovery_cases": discovery,
        },
        "hard_failures": failures,
        "passed": not failures,
    }
    if captures:
        report["captures"] = {
            "sources": sources,
            "extraction": summarize_extraction(capture_extraction),
            "discovery": summarize_discovery(capture_discovery),
            "extraction_cases": capture_extraction,
            "discovery_cases": capture_discovery,
        }
    return report


def _brief(report):
    lines = []
    for scope in ("synthetic", "captures"):
        if scope not in report:
            continue
        for split, s in report[scope]["extraction"].items():
            lines.append(
                f"{scope} extraction {split}: complete {s['recall']['numerator']}/"
                f"{s['recall']['denominator']} positives, precision {s['precision']['numerator']}/"
                f"{s['precision']['denominator']}, false acceptances {s['false_acceptances']}, "
                f"negatives refused {s['negative_refusal_rate']['numerator']}/"
                f"{s['negative_refusal_rate']['denominator']}, restrictions "
                f"{s['seeded_restrictions_retained']['numerator']}/"
                f"{s['seeded_restrictions_retained']['denominator']}, refusals {s['refusal_codes']}"
            )
        for split, s in report[scope]["discovery"].items():
            lines.append(
                f"{scope} discovery {split}: precision {s['precision']['numerator']}/"
                f"{s['precision']['denominator']}, recall {s['recall']['numerator']}/"
                f"{s['recall']['denominator']}, identity false acceptances "
                f"{s['identity_false_acceptances']} over {s['cases']} cases"
            )
    lines.append("hard failures: " + (", ".join(report["hard_failures"]) or "none"))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--corpus", type=Path, default=CORPUS)
    parser.add_argument("--captures", type=Path, action="append", default=[])
    parser.add_argument("--labels", default=LABELS, help="label file name inside each capture dir")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    try:
        report = evaluate(args.corpus, args.captures, args.labels)
    except (OSError, ValueError, KeyError) as error:
        print(f"invalid evaluation input: {type(error).__name__}", file=sys.stderr)
        return 2
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Private by default: capture case names and digests stay owner-readable only.
    descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(report, indent=1, ensure_ascii=False) + "\n")
    print(_brief(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
