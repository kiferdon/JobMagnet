# Telegram expansion, conservative filtering and source ranking

Status: approved by the owner; implemented locally with live source activation separate.

## Intent and agreed direction

The owner wants the supplied Telegram sources added, lower token use as incoming
volume grows, and evidence for later removing sources that produce little value.
The owner chose two stages: a deliberately conservative programmatic filter,
followed by AI screening or combined screening/evaluation, with the latter choice
delegated to the implementer according to token efficiency. Valid and ambiguous
opportunities must survive the first stage. Repost deduplication is not an agreed
addition. Source ranking is advisory; disabling a source remains the owner's call.

This is a multi-service feature. Deliver filtering and ranking first against the
existing content path, then onboard the requested sources with truthful readiness
states. Source access and permitted AI input remain separate acceptance gates.

## Findings in the existing installation

Read-only investigation on 2 November established that both configured readers
advance their cursors. The 16 observed `opento-dev` vacancies were all in
`waiting_content`, rather than failing Telegram ingestion. The semantic queue
accepts descriptions only from Hirify REST through `vacancy.content.ready`;
`ApiVacancyContent` explicitly validates Hirify origin and job URLs. Therefore
adding source entries does not by itself enable their AI evaluation.

Existing mechanisms already provide five-item batches, result caching, durable
leases/retries, versioned observations, owner feedback, and a monitor receipt per
source publication. The cache depends on content and approved profiles/policy.
The three active profiles share substantial criteria. Current requests include
shared candidate snapshots once but repeat profile criteria and judgments.
Do not change the owner's existing daily limits, model or reasoning settings as
an incidental part of this feature.

## Approaches

1. **Programmatic admission followed by combined AI screening/evaluation.** This
   follows the owner's chosen two-stage approach. A single AI request receives
   each admitted description once; obvious irrelevant content has a short result,
   and possible matches receive the evidence needed for full evaluation. It
   avoids an additional screening request for every surviving vacancy.
2. **Programmatic admission, a separate AI screen, then full AI evaluation.** This
   could help if the screen rejects enough material to offset its additional
   input, output and request overhead. Neither the rejection rate nor that saving
   has been measured. It also adds another durable queue and recovery boundary.

The implementer's recommendation is option 1. The owner delegated this choice;
it is not a measured claim that option 1 wins for every future source mix.
Retain measurements that can justify a separate screen later. No additional
provider, model subscription or paid API is introduced.

## Stage 1: conservative programmatic admission

The matcher owns admission decisions, after durably recording the publication and
before requesting AI work. Reader ingestion, cursor advancement and tracked edits
continue independently. A decision records publication identity/revision, policy
fingerprint, filter version, reason code and decision timestamp. Decisions are
idempotent and queryable. A locally skipped publication does not acquire an AI
rejection score or trigger a normal job alert.

The initial active rules skip only structurally empty input with no actionable
links, or a fully matched, audited administrative-only template. A source-specific
template must describe an entire non-vacancy post, rather than one suspicious
word. Promotional/resume regex rules start in observation mode: report what they
would skip without withholding AI evaluation. Activation of a text rule requires
review of its positive and negative fixtures, and the saved version is visible.

Any job cues, application links, conflicting cues, multiple opportunities, parsing
failure or uncertainty veto a text-template skip. Link-only and short posts pass;
they may still await independently obtained content. Do not use absence of C++,
salary, geography, seniority, experience or employment information as a rejection.
Do not infer a mismatch from a channel name, source ranking or incomplete facts.
Unreal/engine, networking, systems and trading roles can be relevant without a
literal C++ keyword. A vacancy embedded in an advertisement must pass.

Regex configuration is validated, bounded and versioned; compile on loading,
limit input and pattern sizes, and fail open on admission errors while recording
a diagnostic. Do not accept arbitrary executable code in configuration.

Keep skipped content subject to the existing retention rules and provide a
preview/reprocess command while it remains available. Manual reprocessing can
bypass stage 1 for one exact publication revision. Edited posts are reconsidered;
a previously skipped administrative post edited into a job must become eligible.
Policy/profile changes invalidate affected decisions without changing source IDs
or reader cursors. No regex strategy can guarantee zero false negatives on all
future text; preservation fixtures and an initial observation mode reduce risk.

Admission is publication-scoped even when existing URL identity handling connects
several publications to one vacancy. A skip affects only that source publication
and its ranking contribution. Recompute the set of admitted current observations
for the vacancy: as long as one remains admitted, that opportunity retains its
eligible AI work/evaluation and notifications. A skipped post cannot suppress a
different source's admitted post. If all observations are skipped, supersede
dependent unsent vacancy work using the existing fences. This aggregation rule is
an implementer decision needed to preserve independent sources.

## Stage 2: combined AI screening and evaluation

Only content with a verified permitted input path enters this stage. Raw Telegram
text does not gain AI eligibility through a regex result or a config review flag.

Use a versioned discriminated result contract:

- `screened_out`: a compact classification and source evidence establishing a
  non-vacancy or an explicitly unrelated role across all supplied profiles.
  Missing keywords or missing requirements are insufficient evidence. Mixed,
  incomplete or uncertain content requires evaluation instead. Screening is
  distinct from an evidence-backed eligibility failure on a valid vacancy.
- `evaluated`: complete validated results for every enabled approved profile,
  preserving the current score/eligibility separation, unknown policies,
  evidence checks, feedback effects, and candidate fact references.

The model receives one immutable shared criterion dictionary, profile references
and the exact content. Byte-equivalent criteria may share one criterion entry;
rules with different operands, unknown handling, weights, profile scopes or
feedback must remain distinct. Profile-specific fit scores and concerns remain
independent. Shared judgments may be returned once and expanded in Python only
when their criterion and policy context are identical. In particular, different
profile-scoped feedback must not be collapsed. Preserve complete independent
validation after expansion.

Keep all requirements and exception clauses in the input. Do not summarize or
truncate a description simply to fit a batch. Existing oversize handling remains
explicit. Reuse current batching and authentication/quota deferral behavior.
Cache keys include screening/prompt/contract versions and every effective policy
input. Pre-change successful jobs are not automatically reevaluated merely to
change prompt format; reuse their validated results when content and effective
policy match. Maintain an explicit legacy-key lookup during migration. New or
changed content uses the new contract. A malformed screening result retries as
invalid output; it must never become an accepted skip.

Screened-out publications remain visible with a reason and can be manually
reevaluated. A versioned internal decision record represents the screening
outcome; do not fabricate a normal evaluation or compatible CV context. Existing
evaluation events remain compatible for evaluated vacancies. New decision events
use the standard versioned envelope, outbox and idempotent consumers. Changes to
full evaluation wire payloads require a new schema rather than editing old ones.

An AI screening decision is keyed to the exact eligible content revision/hash and
policy, and applies only to admitted publications bound to that content. An
admitted publication with another content revision remains pending/evaluable on
its own path; it does not inherit a skip merely by sharing a vacancy ID. If one
vacancy has conflicting current descriptions or classification outcomes, keep it
for evaluation rather than accepting an aggregate screen-out. Normal shared
evaluation results may be reused for publications bound to the same exact content
and effective policy. Source statistics count the publication's own admission and
bound screening/evaluation outcome, never another publication's local skip.

## Source ranking

Start with transparent statistics, derived locally with no AI call. The matcher
owns the statistics and exposes a read-only `source-stats` command and the same
data through the existing dashboard service-query boundary. A new visual
dashboard page and Telegram ranking command are not needed for the first version.

The default reporting window is 30 UTC days, configurable; report its exact
bounds and the beginning of available observations. Each source publication is
counted once by `(source_id, external_id)`, using its latest applicable revision.
Edits, retries, cache hits and evaluation per profile do not increase the incoming
count. Retain existing identity deduplication unchanged. A job already associated
with several sources can contribute once to each source, without claiming which
publisher originated it. Keep the existing source ID for attribution; no new
repost detection or link-archiving feature is required.

For each source report:

- Received publications and latest first-stage pass/skip counts, including reason
  counts and observation-only rule hits.
- AI-screened-out, evaluated, waiting-content, permission-blocked, failed and
  stale-policy counts. Unknown evaluation criteria are not processing failures.
- Chosen, potential and rejected counts using existing `route_results` and the
  current approved profiles/thresholds, both overall and per profile. A job
  matching several profiles contributes once to the overall useful count.
- Useful yield: `(chosen + potential) / settled`, where settled includes completed
  current-policy evaluations, validated AI screening decisions and active local
  skips. Pending, failed, blocked, stale and observation-only skips are excluded
  from the denominator. Also show processing coverage `settled / received`, so
  an inaccessible source cannot look equivalent to an evaluated useless source.
- Actual attributable input/output token usage and cache hits. Batch tokens are
  known exactly only for the batch: show them as apportioned estimates per source,
  splitting equally across batch items, then across associated sources for each
  item. Estimated source totals reconcile to recorded batch totals. Cached input
  tokens are a subset of input tokens, not an additional cost. Show useful items
  per estimated 1,000 tokens as a secondary efficiency statistic, undefined when
  the denominator is zero. Store batch-time attribution so later edits do not
  rewrite past resource usage. Feedback interpretation/CV/assistant tokens are
  excluded from matching-source cost.

Rank eligible sources by the 95% Wilson lower confidence bound for useful yield
(higher first), then useful count, then stable source ID. Default minimum settled
sample is 20. Sources below it are labelled `insufficient_sample` and shown in a
separate group; expose raw yield and counts even there. A source with no settled
items has an undefined yield, not zero. Display coverage beside rank; low
coverage means incomplete evidence. These defaults are the implementer's proposal,
not an owner-agreed definition of usefulness. Do not change collection priority,
AI admission or source activation based on this rank.

Derive first-version statistics from retained receipts/decisions/evaluations and
existing batch usage plus attribution metadata. Do not silently add indefinite
source-content retention. Report unavailable historical coverage explicitly and
never imply that deleted records still contribute. A separate future proposal
may retain bounded, text-free daily aggregates through content cleanup; do not
change cleanup or metadata-retention policy in this feature. Owner feedback stays
available through existing features but does not alter the initial ranking
formula, avoiding a new cross-service feedback contract solely for this ranking.

## Source onboarding and content boundaries

Requested channels, with spelling/case normalized for identity comparison only:

`@forcpp`, `@dev_connectablejobs`, `@gdjobs`, `@DevZoneGD`, `@youritjob`,
`@Relocats`, `@Gamedevjobs`, `@allgigs`, `@c_rabota`,
`@GameDev_and_Tech_vacancy`, `@gamedevjob`, `@cppdevjob`, `@ingamejob_dev`,
`@young_gamedev`, `@forgamedev`, `@ingamejob`, `@ue_pub`; bot: `@g_jobbot`.
`@Gamedevjobs` and `@gamedevjob` are distinct usernames.

Prepare a reviewable source catalog with stable IDs and disabled/unreviewed
defaults, separate from private runtime settings. Use the authorized reader's
metadata-only inspection path, without concurrently opening its locked session,
to resolve peer IDs and protection/access failures. Public page visibility does
not establish reader-account access or content permissions. Activate collection
only after the existing source review prerequisite is satisfied. Existing sources
retain IDs, pins, enabled flags and cursors. New sources baseline at activation;
no unsolicited historical import, automatic channel joins, source-bot messages or
button automation. `@g_jobbot` initially means passive incoming dialog ingestion;
interactive onboarding is a separate explicit operation if needed.

Show separate readiness for reader collection and AI content. The present
Hirify-only contract stays enforced. Where sources link to original jobs, add
direct-source enrichment only after access/processing terms and the adapter's
coverage are verified. A generic arbitrary-link crawler and 17 speculative web
adapters are outside this change. Missing permission or a missing content adapter
is an explicit blocker, never a successful source activation/evaluation claim.

The earlier investigation checked current public metadata and Telegram's API and
content licensing terms. That is not source-specific consent. No source publisher
is contacted automatically. References: https://core.telegram.org/api/terms and
https://telegram.org/tos/content-licensing.

Keep freelance scope separate from employment profile changes. Tag `@allgigs` as
a freelance candidate in the catalog; preserve current profile rules. A new
enabled freelance profile, pay floors, currencies and contract/geographic policy
need owner choices and are deferred rather than guessed or silently activated.

## Reliability, ownership and migration

Matcher migrations add admission/screening decisions and matching usage
attribution under its own schema. Reader metadata and source activation continue
to use reader-owned state. Bot/dashboard consumers receive decisions through
versioned events or service-owned read APIs; no service directly reads another's
tables. Filtering never acknowledges an input before durable receipt/decision and
outbox persistence. Duplicate deliveries, retries and restarts are idempotent.

Reevaluate an edited/reprocessed item under its new content/policy fingerprint;
late results cannot overwrite current decisions. An item that becomes locally
skipped supersedes unsent old evaluations only when no other admitted observation
supports the vacancy. Require any necessary dependent alert/digest invalidation
before exposing a replacement decision; another admitted source's valid evidence
must remain eligible. Historical sent notifications remain historical. Keep
manual digest and planned schedule state behavior unchanged.

Update status/feed views so `locally_filtered`, `screened_out`, `waiting_content`,
`pending` and `failed` are distinguishable. Existing source cursors must never be
reset to repair the evaluation gap. Backfill decision/statistics metadata from
retained records in bounded resumable pages, without requesting new AI results or
notifications. Do not infer missing historic tokens, first-seen times or source
permissions. Keep pending source activation independent of filter deployment.

## Verification and rollout

1. Positive preservation fixtures cover real-shaped C++/systems/game/Unreal/HFT
   opportunities, mixed ads and jobs, negation, multilingual text, link-only posts,
   missing salary/location, no literal C++ and posts with multiple jobs. Every
   valid or ambiguous fixture passes stage 1. Negative cases exercise only the
   narrow active skip rules. Observation-only text rules cannot withhold work.
2. Test per-profile independence, shared-criterion expansion, scoped feedback,
   all result variants, evidence validation, unknown criteria and cache-version
   compatibility. Incorrect/missing evidence cannot validate a screening skip.
3. Real isolated PostgreSQL/RabbitMQ checks cover version fences, retries,
   restarts, edits from skipped to valid, manual reprocessing, outbox delivery,
   partial digests, source isolation and migration/backfill idempotency. Exercise
   shared vacancies where one source becomes skipped while another remains
   admitted, all sources become skipped, and descriptions have conflicting
   screening outcomes.
4. Ranking tests cover a source with only blocked content, no sample, insufficient
   sample, high-volume junk, useful low-volume jobs, several matching profiles,
   edits/replays, retained-data gaps, window boundaries and shared-batch attribution.
5. Compare baseline/new prompt sizes and full response sizes on the same synthetic
   corpus and profile snapshot; record character/byte measurements as estimates,
   distinct from actual model-reported tokens. Demonstrate reduced request
   duplication and short screen-outs while preserving required evidence. Report
   observed savings only; no fixed savings percentage or universal recall claim.
6. Run repository unit/lint/format checks and fresh isolated integration acceptance
   for implemented changes. No personal source content is sent to AI for testing,
   and no paid provider call is required by automated verification.

Roll out narrow active structural rules plus observation-only text rules first.
Inspect reason counts and preservation cases before making a text rule active.
Source-ranking visibility does not automatically prune sources. Report exactly
which requested sources are prepared, inspectable, collectable and AI-evaluable;
unresolved source permission/content adapters remain named limitations.

## Explicit non-goals and remaining implementation choices

No fuzzy repost deduplication, automatic source removal, link archive, new model
provider, automatic applications, increased daily allowances, changed active
employment criteria, guessed freelance thresholds or raw-Telegram AI fallback.
Preserve versioned application-writer contracts and artifact IDs.

The builder may choose module layout, exact migration numbers, pagination and
indexes, bounded regex evaluation technique and compatible internal event names.
Any change that broadens AI content eligibility, modifies retention or requires a
new external source adapter comes back as a concrete additional scope decision.
