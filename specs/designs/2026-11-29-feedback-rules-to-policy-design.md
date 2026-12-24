# Owner feedback rules move into the shared policy

Status: approved by the owner on 2026-11-29 (direction, currency thresholds,
stop factor). Implemented by Claude Opus 5.5 in the owner's Claude Code session.

## Problem

Some owner-feedback rules did work that belongs to the search policy. Hard
feedback forces score 0, so a rejected vacancy lost its professional-fit score.
Rules learned from feedback also covered only the profiles that existed when
the feedback was given. The `/location` setting reached the
model as a separate hard rule next to the shared `work_options` criterion, so
location was judged twice.

| Rule | Replacement |
|---|---|
| A mandatory experience constraint and its clarification | Shared stop factor `exclusions contains_any` for every profile; the clarification is in its operand and already in the professional-fit instructions. |
| A vacancy below the configured pay minimum | `compensation` criterion with owner-set `equivalents` per currency. |
| On-site work outside the allowed countries | Covered by work options. Employer-sponsored relocation remains a separate route. |
| `owner:location` (hard, from `/location`) | Narrows the shared `work_options` criterion itself. |

## Decisions

- **Compensation equivalents.** `Compensation.equivalents` maps currency →
  minimum with the main period and basis. Pay is compared only with the minimum
  in its own currency; nothing is converted; a currency without a minimum stays
  unknown (and `allow_absent` keeps such roles considered). The deterministic
  path uses `Compensation.minimum_in`. Professional-fit policy version
  `professional-fit-v3`.
- **Location in one criterion.** `WorkOptionsPolicy` gains optional
  `onsite_countries` (subset of `allowed_countries`) and `remote_only`, omitted
  when unset so existing snapshots keep their identity. The matcher still emits
  the bot's setting through the rules channel (`mode: "work_options"`) so cache
  keys and queued jobs follow its revision, but `semantic.split_location` /
  `with_location` fold it into each profile's `work_options` operand for the
  cache key, the prompt and validation. It is never shown to the model as a rule
  and needs no feedback effect. Search policy version `search-policy-v2`.
  A batch must share one location setting; stale jobs are superseded before a
  claim, so a mismatch is an error.
- **Eligibility decides.** A location mismatch is a mismatched `work_options`
  outcome: eligibility failed, category rejected, fit score kept. A failed
  eligibility counts as `scored` even when no weighted criterion is known, so it
  never sits in `pending`.
- **Rollout.** Version bumps change cache keys; matcher startup reconciliation
  keeps existing assessments of unchanged content and re-keys queued jobs.
  Nothing is rescored. The shared policy file (private) gains the stop factor
  and equivalents and its `version` is bumped; the four feedback items are
  withdrawn through the bot's withdrawal path, which deactivates their rules
  without a recheck.

## Changes apply to new assessments only (owner decision, 2026-11-29)

Already delivered vacancies gain nothing from rescoring, so profile and policy
changes never rescore and never hide existing assessments:

- `domain.routing.best_result` / `route_results` accept an assessment by any
  version of an active profile; `pending` now means no active profile has
  assessed the vacancy yet. The bot overview marks an older version
  (`profile vN`) instead of replacing the route with "stale profile".
- Instant alerts keep the exact-version check in `plan_delivery`; delivery
  snapshots (`SNAPSHOT_APPROVED_SQL`) are unchanged.
- The profile-version fingerprint guard stays: a version is never reused with
  different content, so every assessment names the criteria it used.
- Runtime `/location` changes, learned feedback rules and withdrawals schedule a
  reconcile recheck (`refresh_policy=False`): jobs keyed to the old setting are
  superseded at claim and their vacancies are requeued with the new setting.
  Before this, they waited for the next matcher restart.
- Deferred: owner matching preferences from `/do` still refresh recent
  vacancies and gate delivery through `assistant_rules_current`; changing that
  touches durable-delivery invariants and needs its own review.

## Validation

Unit tests cover the location fold (prompt, cache-key equality with a directly
narrowed profile, rejection with kept score, batch mismatch, validation of
`onsite_countries`) and compensation equivalents (contract, deterministic
comparison, prompt rule). Full unit suite, Ruff and the isolated Docker harness.
