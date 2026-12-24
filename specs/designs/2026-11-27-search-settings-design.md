# Owner search settings: profile weights and locations

Scope confirmed by the owner on 2026-11-27: from the phone, turn search profiles
on or off and give each a weight (0–1) that scales its final score; choose
between remote-only work and remote plus acceptable locations; keep old
vacancies with their existing scores instead of rescoring them after a profile
version change.

## Ownership and flow

The bot owns the settings (`owner_search_settings`, one snapshot per owner with
a revision). `/profiles` and `/location` show inline panels; each button press
stores a new snapshot, publishes `owner.search-settings.changed` (schema v1,
full snapshot) through the outbox, and edits the panel in place. The matcher
keeps the newest revision it received and ignores older ones. No service reads
another service's tables.

## Profile activity and weight

Weights never change stored assessments. Routing (`domain/routing.py`) takes an
optional `weights` map of active profiles: a paused profile is ignored, and an
active profile's score is multiplied by its weight (default 1, step 0.1) before
thresholds and best-profile selection. The weighted result keeps `raw_score`
and `weight` for display. The bot applies weights to alerts, digests,
`/overview`, CV template suggestions and saved cards; a planned digest stores
the weights it was selected with. The matcher applies the same weights in the
dashboard feed and source statistics. Inactive profiles are still assessed, so
turning one back on is immediate.

## Location

The location setting is `remote_only`, `onsite_countries` (a subset of the
shared policy's allowed countries; none selected means all) and
`employer_relocation`. The default adds nothing to the shared work policy. Any
other choice becomes one owner hard rule (`owner:location`) passed to Codex
with the existing feedback rules for profiles that have `work_options`. Because
rules are part of the assessment key, the rule applies to vacancies assessed
after the change; existing assessments are kept and nothing is rescored. The
bot receives only the allowed country codes (`location_countries`); profile
names come from assessments it already holds, so profile contents stay in the
matcher.

## Old profile versions

The dashboard feed no longer marks a vacancy as pending because its assessment
used an older version of an active profile. It shows that score with an
"earlier profile version" marker. Alerts still require the current approved
profile set, so a new alert is never sent from an outdated assessment.

The matcher's startup recheck used to refresh policy for every vacancy, which
after a profile change re-queued every vacancy for Codex. It now only
reconciles (`refresh_policy=false`, matcher migration 017): an assessment of
unchanged content is kept; new, changed and never-assessed vacancies are
queued. Owner matching rules keep refreshing every vacancy, and a pending
refreshing recheck is never downgraded by a startup one.

## Profiles

Each installation maintains its own private profile catalog. Version changes
refresh the candidate facts snapshot without scheduling a recheck.
