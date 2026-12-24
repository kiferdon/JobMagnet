# Jev matcher comparison (offline experiment)

Status: approved by the owner on 2026-11-28. Executor: Claude Opus 5.5 (owner's
session; one controller, no delegation). Live services are not changed.

## Goal

Measure whether TypeSafe Jev (a probability-only classification model,
`POST https://api.typesafe.ai/v1/systemone`, $0.042 per million input tokens)
can take over the classification part of matcher's Codex assessment, so Codex
is spent only where text generation is needed (evidence quotes, explanation,
card display, post segmentation, feedback interpretation, CV fact selection).

## Owner decisions

- Using the paid Jev API is approved, including sending vacancy text and
  confirmed candidate facts to TypeSafe. The key stays in
  a private key file outside the repository (`secrets/jev-key.txt` for the shadow worker) and never enters logs,
  argv or reports.
- Baseline: existing Codex results only (option 2). No Codex re-runs.
  - 48 vacancies assessed with the current profile versions: full comparison.
  - 52 vacancies assessed with earlier profile versions (stratified, fixed
    seed): compare only criteria unchanged since then (role, skills,
    employment types, compensation, working languages, minimum experience)
    and the owner rules that Codex saw for that job.
- Question set approved as proposed, plus a salary estimate (most likely gross
  monthly USD, ten ordered bands) asked for every vacancy.

### Revision 2026-11-29 (owner review of the first run)

- Removed: a minimum-experience criterion,
  the role-family and country-list choice questions (unused in derivation), the
  work-format choice, the ten-band stated-salary question (now one yes/no
  "at least the profile minimum"); salary estimate uses six bands.
- Employment "not stated" counts as full-time employment.
- Work routes ruled out only by silence are unknown (`work.stated`).
- Profile fit judges the job against the professional focus only; candidate
  readiness is a separate question. Candidate facts travel only with the
  readiness request, because including facts in the shared state changed answers to job questions.
- The owner /location setting (rule mode `work_options`) narrows the work
  questions instead of being asked as a text rule.
- Second comparison: 100 new vacancies (excluding the first sample) against Codex
  results of the profile versions preceding the 2026-11-29 policy change.

## Design

`src/job_watcher/matcher/jev.py` (experiment code, not wired to services):

- `JevClient`: stdlib HTTP client, bearer key, backoff on 429/529 honouring
  `Retry-After`, strict response validation (every question answered with the
  right type, finite probabilities in 0..1), fixed error codes only.
- `build_state` / `build_questions`: one request per vacancy. State is
  `{vacancy_text, candidate_facts}`; questions are atomic and generated from
  active profiles and the job's owner rules (deduplicated across profiles).
- `derive`: code, not the model, maps probabilities to Codex-comparable
  outcomes. Noul yes >= 0.7, no <= 0.3, otherwise unknown; choice uses the
  winning option only when its probability >= 0.6. Category follows
  `semantic._result`: violated -> rejected, unresolved -> potential, else
  strong. Fit score = profile score level / 4. Delivery route uses
  `domain.routing.result_route` with the live thresholds for both models.

`scripts/compare_jev.py` (host operator script):

1. Read the newest Codex job with results per vacancy from the live matcher
   schema (read-only `psql` in the Postgres container; credentials stay there).
2. Select the sample, call Jev (4 parallel requests), derive outcomes.
3. Write raw answers to `private/jev-comparison/<run>/` and the owner report to
   `my/reports/jev-comparison-<run>/report.md`.

Report: per-criterion confusion matrices (Codex x Jev), category and route
agreement, score MAE and rank correlation, owner-rule agreement, screening
flags, salary estimate distribution and its consistency with stated salary,
tokens, cost and latency, and the largest disagreements for manual review.

## Known limits

- Codex is the baseline, not ground truth; disagreements need owner review.
- Atomic questions cannot see interacting conditions (for example remote only
  from one country, on-site only in another); those stay with Codex.
- Codex overall concerns (such as mandatory domain experience) have no Jev
  equivalent; they explain part of the potential/strong gap.
- Salary band mapping supports USD per month operands only; other currencies
  stay unknown, mirroring Codex's no-conversion rule.
- No Codex screening decisions exist in the live data, so screening is only
  checked for false screen-outs.

## Tasks

| # | Task | Model / effort |
|---|------|----------------|
| 1 | `matcher/jev.py` client, questions, derivation | Claude Opus 5.5 / high |
| 2 | Unit tests with synthetic fixtures, no network | Claude Opus 5.5 / high |
| 3 | `scripts/compare_jev.py`, sample and report | Claude Opus 5.5 / high |
| 4 | Run on live data, summarize for the owner | Claude Opus 5.5 / high |

Checks: `ruff check`, `ruff format --check`, unit discovery with `-W error`.

## Revision 2026-12-03: shadow mode

Owner decisions: the Codex prompt stays unchanged for Unity-only roles (A/B
`codex-ab-20261129T1735Z` lowered scores broadly); Jev runs in shadow mode first.
Model/effort: Claude Opus 5.5 (owner session), implementation and review.

- `jev` settings in the matcher configuration (`JevSettings`); requires Codex.
- `matcher/022_jev_shadow.sql`: one row per vacancy and distinct text of recent
  Codex jobs; leased, retried, daily-capped; Codex never reads it.
- `matcher jev-claim|jev-complete|jev-status`; the host `dashboard/jev_worker.py`
  asks Jev (key in `secrets/jev-key.txt`) and the matcher validates the answers
  against its own questions before storing.
- Two decisions per vacancy: strict (as measured on 2026-11-29) and lenient
  (`location_lenient`: a work-options mismatch alone never filters out). On the
  saved runs lenient sends 80/200 instead of 44/200 and recovers one of the two
  location losses, so the choice is left to shadow data.
- `scripts/jev_shadow_report.py`: losses (Codex kept, Jev would drop) per variant.
- Acceptance: unit and isolated-PostgreSQL integration tests; full suite; ruff.
  Enabling it live and any real filtering need the owner's go-ahead.
