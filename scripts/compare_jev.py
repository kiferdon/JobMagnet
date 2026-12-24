#!/usr/bin/env python3
"""Offline comparison of Jev classification against stored Codex matcher results.

Reads the newest Codex result per vacancy from the live matcher schema (read-only,
through ``psql`` inside the Postgres container so credentials stay there), asks Jev
one request per sampled vacancy, derives Codex-comparable outcomes in code and
writes raw answers to ``private/jev-comparison/<run>/`` and an owner report to
``my/reports/jev-comparison-<run>/``. Nothing is written to any service database.
See ``specs/plans/2026-11-28-jev-matcher-comparison.md``.
"""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import random
import statistics
import subprocess
import sys
import time
import uuid

from job_watcher.config_delivery import MatchThresholds
from job_watcher.contracts.live import LiveProfile
from job_watcher.domain.routing import result_route
from job_watcher.matcher import jev
from jev_comparison_report import best_route, report_html

FIXED_FIELDS = (
    "role",
    "skills",
    "employment_types",
    "compensation",
    "working_languages",
    "experience_years_min",
)
QUERY = """
SELECT json_build_object(
  'vacancy_id', j.vacancy_id, 'job_id', j.job_id, 'created_at', j.created_at,
  'text', j.text_body, 'feedback_rules', COALESCE(j.feedback_rules, '[]'::jsonb),
  'content_url', j.content_url, 'results', r.results,
  'post_only', EXISTS (SELECT 1 FROM matcher.observations o
    WHERE o.vacancy_id = j.vacancy_id AND o.payload->>'text' = j.text_body))::text
FROM (
  SELECT DISTINCT ON (j.vacancy_id) j.*
  FROM matcher.codex_jobs j JOIN matcher.codex_job_results r USING(job_id)
  WHERE j.text_body IS NOT NULL
  ORDER BY j.vacancy_id, j.created_at DESC
) j JOIN matcher.codex_job_results r USING(job_id);
"""

JOBS_QUERY = """
SELECT json_build_object(
  'job_id', job_id, 'text', text_body, 'content_url', content_url,
  'feedback_rules', COALESCE(feedback_rules, '[]'::jsonb),
  'post_only', EXISTS (SELECT 1 FROM matcher.observations o
    WHERE o.vacancy_id = j.vacancy_id AND o.payload->>'text' = j.text_body))::text
FROM matcher.codex_jobs j WHERE job_id = ANY(ARRAY[{ids}]::uuid[]);
"""
LINKS_QUERY = """
SELECT json_build_object(
  'vacancy_id', v.vacancy_id,
  'application_url', (SELECT vv.application_url FROM matcher.vacancy_versions vv
    WHERE vv.vacancy_id = v.vacancy_id ORDER BY vv.vacancy_version DESC LIMIT 1),
  'publications', (SELECT COALESCE(json_agg(DISTINCT jsonb_build_object(
      'source', o.source_id, 'url', o.payload->>'publication_url')), '[]'::json)
    FROM matcher.observation_heads h JOIN matcher.observations o
      USING (source_id, external_id, source_revision)
    WHERE o.vacancy_id = v.vacancy_id))::text
FROM matcher.vacancies v WHERE v.vacancy_id = ANY(ARRAY[{ids}]::uuid[]);
"""


def id_list(values):
    return ",".join("'%s'" % uuid.UUID(value) for value in values)


def fetch_rows(container, query=QUERY):
    run = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            container,
            "sh",
            "-c",
            'psql -U "$POSTGRES_USER" -d job_watcher -At -v ON_ERROR_STOP=1',
        ],
        input=query,
        text=True,
        capture_output=True,
        timeout=120,
    )
    if run.returncode:
        raise SystemExit("matcher export failed (psql exit %d)" % run.returncode)
    return [json.loads(line) for line in run.stdout.splitlines() if line.strip()]


def attach_links(container, sample):
    found = fetch_rows(container, LINKS_QUERY.format(ids=id_list(r["vacancy_id"] for r in sample)))
    links = {item["vacancy_id"]: item for item in found}
    for row in sample:
        row["links"] = links.get(row["vacancy_id"], {})


def classify(row, versions, thresholds):
    results = {r["profile_id"]: r for r in row["results"]}
    current = set(versions) <= set(results) and all(
        results[p]["profile_version"] == v for p, v in versions.items()
    )
    categories = {r["category"] for r in results.values()}
    scores = [Decimal(r["score"]) for r in results.values() if r.get("score") is not None]
    best = max(scores, default=Decimal(0))
    if "strong" in categories:
        stratum = "strong"
    elif categories == {"rejected"}:
        stratum = "rejected"
    elif best > thresholds.hard:
        stratum = "high"
    elif best >= thresholds.soft:
        stratum = "mid"
    else:
        stratum = "low"
    return current, stratum


def select_sample(rows, versions, thresholds, *, current_size, older_size, seed):
    rng = random.Random(seed)
    current, strata = [], defaultdict(list)
    for row in sorted(rows, key=lambda r: r["vacancy_id"]):
        is_current, stratum = classify(row, versions, thresholds)
        row["stratum"] = stratum
        if is_current:
            row["group"] = "current"
            current.append(row)
        elif any(r["profile_id"] in versions for r in row["results"]):
            row["group"] = "older"
            strata[stratum].append(row)
    rng.shuffle(current)
    older, quotas = [], {"strong": None, "high": 15, "mid": 15, "low": 8}
    for stratum, quota in quotas.items():
        pool = strata[stratum]
        rng.shuffle(pool)
        older += pool if quota is None else pool[:quota]
    rest = [row for s, pool in strata.items() for row in pool if row not in older]
    rng.shuffle(rest)
    rejected_first = sorted(rest, key=lambda r: r["stratum"] != "rejected")
    older += rejected_first[: max(0, older_size - len(older))]
    return current[:current_size] + older[:older_size]


def ask_all(client, sample, profiles, workers):
    def one(row):
        questions = jev.build_questions(profiles, row["feedback_rules"])
        started = time.monotonic()
        answers, usage = {}, dict(input_tokens=0, output_tokens=0)
        state = jev.build_state(row["text"], profiles)
        try:
            for part_state, part_questions in jev.split_requests(state, questions):
                found, used, model = client.ask(part_state, part_questions)
                answers.update(found)
                usage = {k: usage[k] + used[k] for k in usage}
        except jev.JevError as failure:
            return dict(error=failure.code, seconds=time.monotonic() - started)
        return dict(
            answers=answers,
            usage=usage,
            model=model,
            seconds=time.monotonic() - started,
            questions=len(questions),
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, sample))


def codex_view(result):
    criteria = {}
    for entry in result.get("breakdown", []):
        criteria[entry["field"]] = entry["outcome"]
    return criteria


def codex_evidence(result, field):
    prefix = field + ": "
    return next((e[len(prefix) :] for e in result.get("evidence", []) if e.startswith(prefix)), "")


def _top_level(answer):
    return int(max(answer["probabilities"], key=answer["probabilities"].get))


def compare(sample, answers, profiles, thresholds, baseline=None):
    by_id = {p.id: p for p in profiles}
    baseline = baseline or {}
    fields = defaultdict(Counter)
    categories, routes, rules_cmp = Counter(), Counter(), defaultdict(Counter)
    scores, conflicts, flips, salary, extras = [], [], [], Counter(), Counter()
    screening, not_vacancies, open_scores = Counter(), [], []
    prefilter = dict(total=0, skipped=0, lost=0, lost_ids=[])
    variants = defaultdict(list)
    for row, reply in zip(sample, answers):
        if "error" in reply:
            continue
        a = reply["answers"]
        derived = jev.derive(a, profiles, row["feedback_rules"])
        reply["derived"] = derived
        screening["vacancies"] += 1
        if jev.noul_state(a["screen.is_vacancy"]) is False:
            screening["jev_not_vacancy"] += 1
            not_vacancies.append(
                dict(
                    vacancy_id=row["vacancy_id"],
                    codex=sorted({r["category"] for r in row["results"]}),
                    snippet=" ".join(row["text"].split())[:140],
                )
            )
        screening["jev_unsure_vacancy"] += jev.noul_state(a["screen.is_vacancy"]) is None
        screening["jev_multiple_positions"] += (
            jev.noul_state(a["screen.multiple_positions"]) is True
        )
        estimate = jev.salary_estimate(a)
        salary["estimate:" + estimate["band"]] += 1
        stated = jev.choice_state(a.get("salary.stated", {"probabilities": {"?": 1}}))
        salary["stated:" + str(jev.SALARY_STATED.get(stated, "uncertain"))] += 1
        enough = jev.noul_state(a["salary.at_least.usd"]) if "salary.at_least.usd" in a else None
        if jev.SALARY_STATED.get(stated) == "USD" and enough is not None:
            low = jev.SALARY_BANDS[_top_level(a["salary.estimate"])][0]
            salary["usd_estimate_within_one_band"] += (low >= 3000) == enough
            salary["usd_stated_total"] += 1
        for name in jev.EXTRA_QUESTIONS:
            extras[name] += jev.noul_state(a[name]) is True
        if row["group"] == "current":
            prefilter["total"] += 1
            if best_route(list(derived.values()), thresholds) == "rejected":
                prefilter["skipped"] += 1
                if best_route(row["results"], thresholds) != "rejected":
                    prefilter["lost"] += 1
                    prefilter["lost_ids"].append(row["vacancy_id"])
        for result in row["results"]:
            pid = result["profile_id"]
            if pid not in derived:
                continue
            mine = derived[pid]
            codex = codex_view(result)
            same_version = result["profile_version"] == baseline.get(pid, by_id[pid].version)
            result["comparable"] = same_version
            for field, outcome in mine["criteria"].items():
                if field not in codex or not (same_version or field in FIXED_FIELDS):
                    continue
                fields[field][(codex[field], outcome)] += 1
                if {codex[field], outcome} == {"matched", "mismatched"}:
                    conflicts.append(
                        dict(
                            vacancy_id=row["vacancy_id"],
                            group=row["group"],
                            profile_id=pid,
                            field=field,
                            codex=codex[field],
                            jev=outcome,
                            codex_evidence=codex_evidence(result, field)[:200],
                        )
                    )
            applied = set(result.get("feedback_applied", []))
            for rule in jev.condition_rules(row["feedback_rules"]):
                if pid not in rule["profile_ids"] or rule["rule_id"] not in mine["feedback"]:
                    continue
                state = mine["feedback"][rule["rule_id"]]
                key = rule["mode"] + ": " + rule["condition"]
                rules_cmp[key][
                    (
                        "applied" if rule["rule_id"] in applied else "not applied",
                        {True: "applied", False: "not applied", None: "unsure"}[state],
                    )
                ] += 1
            if not same_version:
                continue
            categories[(result["category"], mine["category"])] += 1
            if result["category"] != mine["category"]:
                flips.append(
                    dict(
                        vacancy_id=row["vacancy_id"],
                        profile_id=pid,
                        codex=result["category"],
                        jev=mine["category"],
                        codex_score=result.get("score"),
                        jev_score=mine["score"],
                        jev_violated=mine["violated"],
                        codex_violated=result.get("violated", [])[:3],
                    )
                )
            if result.get("score") is not None and mine["score"] is not None:
                scores.append((float(result["score"]), float(mine["score"])))
                if result["category"] != "rejected":
                    open_scores.append((float(result["score"]), float(mine["score"])))
                    if mine.get("readiness") is not None and not mine["feedback_excluded"]:
                        ready = float(mine["readiness"])
                        fit = float(mine["score"])
                        for label, value in (
                            ("Только готовность кандидата", ready),
                            ("Вакансия 75% + готовность 25%", 0.75 * fit + 0.25 * ready),
                            ("Вакансия 50% + готовность 50%", 0.5 * fit + 0.5 * ready),
                        ):
                            variants[label].append((float(result["score"]), value))
                routes[(result_route(result, thresholds), result_route(mine, thresholds))] += 1
    return dict(
        fields=fields,
        categories=categories,
        routes=routes,
        rules=rules_cmp,
        scores=scores,
        conflicts=conflicts,
        flips=flips,
        salary=salary,
        extras=extras,
        screening=screening,
        not_vacancies=not_vacancies,
        open_scores=open_scores,
        prefilter=prefilter,
        score_variants=dict(variants),
    )


def write_report(root, run_id, sample, answers, stats, thresholds, profiles):
    reports = root / "my/reports" / f"jev-comparison-{run_id}"
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / "report.html"
    path.write_text(report_html(run_id, sample, answers, stats, thresholds, profiles))
    return path


def load_run(args, run_id, profiles, *, check_versions=True):
    """Sample rows and stored answers of an earlier run, with job text from the database."""
    raw = args.root / "private/jev-comparison" / run_id / "raw.jsonl"
    records = [json.loads(line) for line in raw.read_text().splitlines() if line.strip()]
    versions = {p.id: p.version for p in profiles}
    for record in records:
        for pid, mine in record.get("derived", {}).items():
            if check_versions and versions.get(pid) != mine["profile_version"]:
                raise SystemExit("profile %s changed since run %s" % (pid, run_id))
    jobs = fetch_rows(args.container, JOBS_QUERY.format(ids=id_list(r["job_id"] for r in records)))
    jobs = {job["job_id"]: job for job in jobs}
    sample, answers = [], []
    for record in records:
        job = jobs[record["job_id"]]
        sample.append(
            dict(
                vacancy_id=record["vacancy_id"],
                job_id=record["job_id"],
                group=record["group"],
                stratum=record["stratum"],
                results=record["codex"],
                text=job["text"],
                content_url=job["content_url"],
                feedback_rules=job["feedback_rules"],
                post_only=job["post_only"],
            )
        )
        answers.append(
            {k: record[k] for k in ("answers", "usage", "model", "seconds", "error") if k in record}
        )
    return sample, answers


def rerender(args, profiles, thresholds):
    """Rebuild the report of an earlier run from its raw answers; no Jev calls."""
    sample, answers = load_run(args, args.from_run, profiles)
    attach_links(args.container, sample)
    stats = compare(sample, answers, profiles, thresholds)
    path = write_report(args.root, args.from_run, sample, answers, stats, thresholds, profiles)
    print(json.dumps(dict(report=str(path))))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--container", default="jobmagnique-live-postgres-1")
    parser.add_argument("--current", type=int, default=48)
    parser.add_argument("--older", type=int, default=52)
    parser.add_argument("--seed", type=int, default=20261128)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--model", default=jev.DEFAULT_MODEL)
    parser.add_argument("--dry-run", action="store_true", help="select and build, no API calls")
    parser.add_argument("--from-run", help="rebuild the report of this run id, no API calls")
    parser.add_argument("--same-sample", help="ask Jev again for the sample of this run id")
    parser.add_argument(
        "--exclude-run", action="append", default=[], help="skip vacancies sampled by this run"
    )
    parser.add_argument(
        "--baseline-versions",
        help="Codex profile versions to compare with, e.g. profile-one=8,profile-hft=4",
    )
    args = parser.parse_args()

    config = json.loads((args.root / "private/live/matcher.json").read_text())
    profiles = [LiveProfile.model_validate_json(json.dumps(p)) for p in config["profiles"]]
    thresholds = MatchThresholds.model_validate_json(
        json.dumps(config.get("match_thresholds") or {})
    )
    if args.from_run:
        return rerender(args, profiles, thresholds)
    if not args.key_file and not args.dry_run:
        parser.error("--key-file is required for a new run")
    versions = {p.id: p.version for p in profiles if p.enabled}
    baseline = {}
    if args.baseline_versions:
        for item in args.baseline_versions.split(","):
            pid, _, version = item.partition("=")
            baseline[pid.strip()] = int(version)
        versions = dict(baseline)
    if args.same_sample:
        sample, _ = load_run(args, args.same_sample, profiles, check_versions=False)
        rows = sample
    else:
        rows = fetch_rows(args.container)
        skip = {
            json.loads(line)["vacancy_id"]
            for run in args.exclude_run
            for line in (args.root / "private/jev-comparison" / run / "raw.jsonl")
            .read_text()
            .splitlines()
            if line.strip()
        }
        rows = [row for row in rows if row["vacancy_id"] not in skip]
        sample = select_sample(
            rows,
            versions,
            thresholds,
            current_size=args.current,
            older_size=args.older,
            seed=args.seed,
        )
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    sizes = [
        len(json.dumps(jev.build_questions(profiles, r["feedback_rules"]), ensure_ascii=False))
        + len(json.dumps(jev.build_state(r["text"], profiles), ensure_ascii=False))
        for r in sample
    ]
    print(
        json.dumps(
            dict(
                exported=len(rows),
                sample=len(sample),
                groups=Counter(r["group"] for r in sample),
                strata=Counter(f"{r['group']}/{r['stratum']}" for r in sample),
                request_chars_max=max(sizes, default=0),
                request_chars_mean=int(statistics.mean(sizes)) if sizes else 0,
            )
        ),
        flush=True,
    )
    if args.dry_run:
        return 0
    key = args.key_file.read_text().strip()
    client = jev.JevClient(key, model=args.model)
    del key
    answers = ask_all(client, sample, profiles, args.workers)
    attach_links(args.container, sample)
    stats = compare(sample, answers, profiles, thresholds, baseline)

    private = args.root / "private/jev-comparison" / run_id
    private.mkdir(parents=True, mode=0o700)
    with (private / "raw.jsonl").open("w") as stream:
        for row, reply in zip(sample, answers):
            stream.write(
                json.dumps(
                    dict(
                        vacancy_id=row["vacancy_id"],
                        job_id=row["job_id"],
                        group=row["group"],
                        stratum=row["stratum"],
                        post_only=row.get("post_only"),
                        text_chars=len(row["text"]),
                        codex=row["results"],
                        **reply,
                    ),
                    ensure_ascii=False,
                    default=str,
                )
                + "\n"
            )
    os.chmod(private / "raw.jsonl", 0o600)
    path = write_report(args.root, run_id, sample, answers, stats, thresholds, profiles)
    print(json.dumps(dict(report=str(path), raw=str(private / "raw.jsonl"))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
