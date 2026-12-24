# CV preparation from an owner-supplied job URL

Status: implemented for the owner's requested fix using the defaults below; no
separate design approval is claimed. Planning: `gpt-6.1-sol`, `high`.

## Problem and intended behavior

A request such as `/do generate cv for this job https://careers.example.test/jobs/42`
could resolve to `send_job_card`, which only looks up saved jobs. An unknown URL
thus never reached retrieval or CV preparation. Some job pages return HTML
without JobPosting JSON-LD and need a scoped detail adapter.

An owner asking for a first CV from a concrete public job URL gets a durable
preparation request. A saved usable URL reuses its existing context/card. A new
URL is fetched by web-reader and becomes a manual job target with exact complete
content and `ApplicationContextV2`. The owner receives the existing Prepare CV
flow, chooses template/language, and explicitly selects Generate PDF. Generation
continues through `DraftRequestV4` and `ArtifactStore`. The explicit generation
step is a proposed default matching the existing UI, not a claim the owner
approved new behavior.

## Approaches considered

1. Extend saved-card lookup to silently import any unknown URL. Small at the
   interpreter layer, but changes lookup semantics and obscures async outcomes.
2. Add `prepare_custom_job` and dedicated owner-provenance retrieval events.
   Recommended: explicit intent, durable lifecycle, existing retrieval safety,
   and no invented source publication or matching result.
3. Import the URL through matcher as a synthetic discovered vacancy. Rejected:
   unnecessary matching/model work and misleading provenance/source statistics.

The second approach is the proposed default selected for this plan. Preserve
`send_job_card` for ordinary saved-job/unknown lookup requests and `revise_cv`
for revisions of an existing draft.

## Boundaries and contracts

Add a validated `prepare_custom_job` assistant action with one HTTP(S) URL. URL
validation is shared with the existing public target policy. Bot enforces owner
authorization before durable mutation. Interpreter examples distinguish first-CV
requests containing URLs from card lookups and existing-draft revisions.

Use separate versioned custom-description request/result contracts and events,
carrying an opaque request ID, owner ID, requested URL, and exact result/content
provenance. Keep the standard envelope (`event_id`, `schema_version`,
`occurred_at`, `correlation_id`, `payload`). Do not construct a fake
`PublicationReference` or Telegram message. Reuse original-page content origins
and exact hashes where valid; custom provenance is the owner request.

Web-reader reuses `OriginalProcessor` safe HTTP, DNS/redirect validation, bounded
response handling, cache, concurrency, host cooldown and retry behavior through
small hooks or a dedicated subclass. Do not fork the network safety algorithm.
Only web-reader performs HTTP. Authentication/CAPTCHA, listings, ambiguous jobs,
missing descriptions and denied/unavailable pages produce descriptive failures;
there is no fabricated fallback text or new AI extraction call.

Bot persists a request keyed by assistant task/action and a manual target with
context. Request creation and outbox publication are atomic. Result processing
validates owner/request identity and active status, is idempotent, and settles
the durable assistant outcome. A stale pending checkpoint cannot replace a
settled outcome. Duplicate/restarted processing must neither send duplicate
cards nor create duplicate drafts. Cancelled/superseded requests ignore late
results. Reuse canonical saved targets only when complete/current content exists.

Application-writer independently consumes successful custom results and persists
the exact content by key/hash in its own schema. A request arriving before its
content is available follows existing durable retry behavior. Each service owns
its tables; no cross-service table reads. Manual targets never require fake
scored evaluations, and never enter matching, urgent alerts, digest snapshots,
source ranking, or planned delivery state. Preserve candidate fact boundaries,
template/language selection, owner-only callbacks, versioned requests and artifact
IDs; no binaries or container paths cross event boundaries.

## MY.GAMES parser

Support the exact `careers.my.games` host with `/<locale>/<numeric-id>` job paths.
The sampled SSR page has a unique title in `.careers-detail__header
h1.section-title` and one `article.text.careers-detail__content` inside
`.careers-detail__body`. Extract only that detail scope, keeping all intro,
duties, requirements, offer, geography and remote restrictions. Exclude forms,
footer and unrelated recommendations. Missing/ambiguous title or article is a
failure. Do not treat a listing, wrong host or non-job path as this adapter.

## Acceptance and limits

- Both first-CV phrasings resolve to the new action; plain saved-card lookup and
  revision behavior remain stable. Non-owner requests/callbacks cannot act.
- An unknown valid URL moves pending → complete → Prepare CV → explicit Generate
  PDF, producing `DraftRequestV4` with the exact retrieved hash and artifact IDs.
- A known complete URL reuses existing context. Unknown ordinary lookups retain
  their current descriptive not-found behavior.
- Failed, ambiguous or listing retrieval settles clearly without a CV/context;
  retry, restart, duplicate and out-of-order results cannot resurrect cancelled
  work or overwrite terminal outcomes.
- Bot/writer consume separate durable result queues; acknowledgement follows
  durable storage, and outbox confirmations/retries remain intact.
- Synthetic MY.GAMES tests prove whole-description extraction and conservative
  rejection; a representative URL can be checked separately as a manual smoke
  test. The unit test uses synthetic HTML.
- Fresh isolated migrations/integration and existing suite pass; report any
  infrastructure unavailable. No live DB writes, deployment or publication is
  authorized by this planning artifact.

No automatic applications, source discovery/backfill, CAPTCHA bypass, unrelated
parser expansion, extra paid API/hosting, or changes to `job-watcher-spec.md`.
