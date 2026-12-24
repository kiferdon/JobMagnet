# Jev pre-filter in front of Codex

Status: approved by the owner on 2026-12-15 ("enable Jev as a strict filter with
0.33"). Executor: Claude Opus 5.5, one controller, no delegation (model and
effort recorded per the model-routing rule).

## Evidence

Shadow mode ran 2026-12-03..15: 1292 texts, $0.40, two terminal failures, p90
lag about one minute. Codex kept 143 of 1246; the strict decision at cutoff 0.35
would send 17% of texts to Codex and lose 21. The owner reviewed the losses:
location and compensation drops are correct (Codex was lenient there); only one
borderline vacancy (filter score 0.32) should have passed. Owner chose strict
mode with cutoff 0.33.

## Behavior

- `jev.mode`: `shadow` (default, unchanged behavior) or `filter`. Live config:
  `{"enabled": true, "mode": "filter", "cutoff": 0.33}`.
- Jev judges each Codex job (vacancy text plus profiles plus owner rules, i.e.
  the Codex cache key), so a profile or rule change gets a fresh decision. The
  shadow row moves from one per (vacancy, text) to one per Codex job.
- In filter mode a fresh pending Codex job (no attempts yet, not forced) is not
  claimed by Codex until Jev decided it:
  - strict send: Codex assesses it as before;
  - strict drop: the job becomes `screened_out` and the vacancy
    `screened_out` with reason `jev_<reason>` (`jev_criteria`, `jev_low_score`,
    `jev_not_vacancy`); Codex never sees it;
  - Jev failed, or no decision within `filter_wait_minutes` (default 30): Codex
    assesses it (fail-open; Jev outages never block matching).
- Lenient decisions are still recorded for comparison.
- Owner visibility: the dashboard labels these vacancies "Jev filtered" with the
  reason; the "AI screened out" category lists them. `reprocess-publication`
  forces a full Codex assessment (`force_evaluation`) and bypasses Jev.
- A vacancy whose every current source text was screened out is
  `screened_out` (previously it stayed pending when it had several sources).
- Jev claims jobs still waiting for it before shadow-only work.

## Rollback

Set `jev.mode` to `shadow` (or `enabled` false), regenerate configs and recreate
the matcher: waiting jobs go to Codex immediately. Vacancies already dropped stay
screened out until reprocessed or re-enqueued.

## Tasks

1. Settings, migration 023 (per-job rows), gate in `claim_batch` and
   `matcher_ready`, apply drops on Jev completion and before Codex claims,
   settlement reason, `jev-status` counts.
2. Dashboard reason label; operations guide.
3. Unit and integration tests; `ruff`; full unit discovery; isolated harness.
4. Live: rebuild images including `bootstrap`, regenerate configs, verify
   migration and the first filtered jobs.
