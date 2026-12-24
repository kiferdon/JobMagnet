# Reliable original retrieval and LinkedIn job discovery

**Status:** proposal requested by the owner; implementation and deployment are
not authorized by this planning request. The owner selected inclusion of optional
local rendering. All other new defaults below are recommendations.
**Planning:** `gpt-6.1-sol` / `high`.

This adds work after the [implemented generic extraction design](2026-11-20-generic-job-extraction-design.md).
Preserve that work, the [original retrieval design](2026-11-03-original-vacancy-retrieval-design.md),
the [custom URL design](2026-11-11-custom-job-cv-design.md), and `job-watcher-spec.md`.
The [implementation plan](../plans/2026-11-20-retrieval-reliability.md) names tasks
and checks. No additional API/hosting costs, authentication automation, CAPTCHA
bypass, automatic applications, production replay or publication are included.

## Evidence and failure classes

Private evidence: `private/diagnostics/provided-examples-20261120/report.md`,
`confirmed-causes.json`, `structure.json`, `link-scope-diagnostics.json`,
`linked-job-results.json`, `playrix-diagnostics.json`, and
`playrix-address-diagnostics.json`. These are completed observations, not a new
coverage claim. Current local code completes none of the four supplied inputs.

| Example | Observed boundary | Expected result after the relevant stage |
| --- | --- | --- |
| `lnkd.in/p/dVYAhx5Q` | Redirected primary post contains a regional LinkedIn job link; recognition tests the raw host although canonical admission succeeds. | Discover canonical job `4484866552`, retaining the raw regional href and actual redirect chain. Its guest-job endpoint timed out separately: description remains retrying/timeout unless a later exact fetch succeeds. |
| `lnkd.in/p/d5mWTkU8` | Explicit 8bitplay link appears in a comment whose author profile reference matches the primary post author; comments are currently excluded. | Discover that author's link, independently retrieve the original, and preserve separate post/comment/employer provenance. Existing direct fetch extracted 5284 characters; synthetic end-to-end success and a fresh live recheck are still required. |
| Supercell supplied Project R.I.S.E URL | One 5973-character main region contains a role title and four section headings, all `h1`. | Accept one complete role, retaining duties, requirements and location restrictions. No requirement to reproduce incidental whitespace/character counts. |
| Playrix supplied AI-native engineer URL | Reader timed out twice; another validated public CDN address returned a 3024-byte JavaScript shell with seven visible characters. | Address fallback may recover transport; shell remains `render_required` or `unsupported_extraction`. Complete recovery requires an exact supported data source or proven safe optional rendering; HTTP 200 is insufficient. |

## Approaches and recommendation

1. Four domain-specific exceptions are small but leave the same structural
   failures elsewhere and can weaken ambiguity checks.
2. Fix shared identity, scope and transport boundaries; add exact public-data
   adapters only where their identity contract is evidenced. **Recommended core.**
3. Render every page in a browser. This expands network/resource exposure and
   latency unnecessarily. Include rendering only as an optional final fallback,
   disabled by default, after an explicit feasibility/security exit decision.

Keep web-reader as the sole external-fetch owner. Matcher owns the current
opportunity graph; bot/writer retain their own durable projections. No shared
service tables, new matching AI calls or changes to `ArtifactStore`.

## Shared extraction and link identity

`domain/job_links.py` already canonicalizes regional LinkedIn job links.
`readable_pages.post_links()` currently calls `_is_job_link()` on the original
link; use the admitted canonical candidate for recognition and deduplication.
Preserve raw href, normalized candidate and independently verified final URL as
different evidence. Normalization or wrapper unwrapping is not a verified HTTP
redirect and cannot create a cross-site content alias. Keep shortlinks bounded
by safe HTTP. Reject conflicting path/query job IDs and duplicate conflicting
`currentJobId` values; preserve unknown identity-bearing query parameters for
ordinary sites. Reject lookalike hosts, unsafe/malformed wrappers and profiles.

Replace `validated_description()`'s count-of-`h1` rule with title/section
semantics inside one coherent region. Recognize duties, skills, benefits and
location section labels independently of HTML heading level. A unique full role
title plus affirmative duties/requirements/conditions must still be required;
two independently described role subjects remain ambiguous. Keep outer
restrictions, editorial/preview/login refusals, and structured exact-job adapter
precedence. No longest-body selection or truncating to make content fit.

Use Unicode compatibility normalization and bounded decorative-prefix removal
only in a **detection view**. Mathematical-bold letters, emoji bullets and
apostrophe variants must not prevent evidence recognition. Extracted evidence
text and its content hash keep the original characters and ordering under the
existing readable-text whitespace policy; no normalized detection text reaches
scoring or CV context.

## Author-comment discovery and durable provenance

Add a separate links-only discovery pass on the already identified primary
LinkedIn card. Select its author by stable identifier or strict canonical
LinkedIn profile reference bound to that card's `SocialMediaPosting`/author
metadata. Require the same key on a top-level comment. Display names, similar
profile paths, text mentions, unrelated cards, nested replies and recommendations
cannot establish authorship. Missing/conflicting identity yields no comment
admission. Comment prose never becomes a description, even if it looks complete.

Initial scope is public comments delivered with the primary HTML response:
no login, pagination, profile fetching or comment crawling. Recommended limits:
100 inspected top-level comments, 20 admitted links, existing 2 MiB response and
30-second total retrieval bounds. Hitting a discovery limit is an explicit partial
observation, not a complete empty snapshot or silent truncation.

The current strict `DescriptionResult` contains only `links`; it cannot represent
authorship, comment changes, empty replacement or discovery freshness. In
addition, `matcher.opportunities.expand_listing()` unions old active links with
new ones. **Recommend version 2 source retrieval request/result contracts**,
preserving v1 decoding, custom-owner v1 routes and ordinary content contracts:

- Source requests/results carry a matcher-allocated `retrieval_generation` and
  bounded extraction/config version. `DescriptionResultV2` adds typed safe diagnostics
  and a `discovery` outcome with a `LinkDiscoverySnapshot`, which may be empty.
  Existing `listing` semantics remain for legacy listings; successful content
  still requires exact complete `VacancyContent` and may carry its post snapshot.
  Keep Telegram-reference request events at their existing version.
- Snapshot: canonical fetched post target, verified document final URL/redirects,
  bound activity/share and author key, `observed_at` in UTC, document hash,
  deterministic evidence-set fingerprint, scope/completeness, and link evidence.
  Evidence: raw source href, normalized candidate, `post_body`/`author_comment`,
  comment stable ID when available (otherwise scoped evidence fingerprint),
  comment revision hash and author key. Store only bounded necessary evidence;
  private storage may contain source hrefs, logs/UI get sanitized hosts/paths.
- Matcher keeps immutable discovery snapshots and a current head per parent
  publication + retrieved post scope. New scheduled generations fence older
  refreshes even when the Telegram source revision/hash did not change. Duplicate
  request/snapshot results have no extra effects; v1 cannot overwrite a v2 head.
- A complete successful observation **replaces only that scope's observed link
  set**. Empty replaces empty; changed/absent comments retire obsolete evidence
  edges and dependent current work, while another current source/scope can keep
  the same vacancy alive. Absence means no current evidence in this public
  surface, not proof the employer removed the job. Incomplete/unavailable
  observations cannot assert removal; preserve history and expose stale/partial
  discovery. Late content for retired bindings cannot revive them or supply CV
  context. Never mutate a real source publication revision to simulate refresh.

Add service-owned migrations for versioned web cache metadata and matcher
discovery heads/edges. Use a recommended 15-minute comment-discovery cache TTL,
bounded by existing cache limits; cache hits retain original observation time.
Cache keys include extractor/config version and discovery scope; legacy cache
entries are misses for v2 discovery. Rebind source/owner/request identity on cache
reuse without rewriting web evidence. Explicit refresh uses a new generation
and bypasses the affected discovery cache. No polling schedule is introduced;
refresh occurs on normal requests, expiry or explicit selective replay.

Custom URL retrieval keeps existing v1 request/result contracts, immutable request
IDs and bot-owned pending/owner/target/cancellation checks. No custom generation,
new bot persistence or custom replay is introduced. Shared fetch/cache code must
emit the requesting route's version: an internal discovery becomes a v1 listing
if nonempty, or a named missing-description failure if empty. Strip v2-only
fields when rebinding cached complete content for custom v1; a legacy cache entry
cannot manufacture source-v2 discovery evidence. Preserve current non-CV listing
behavior; never invent a publication, choose one link or pass comment prose to
the writer. Custom replay is explicitly deferred to a future bot-owned design.

## Transport fallback and error taxonomy

`safe_http._resolve()` validates every DNS answer but returns the first address.
Return a deduplicated validated A/AAAA candidate set. Validate the whole set
before contacting any candidate; one private/mixed/invalid answer blocks all.
Pin each contacted address and retain original Host, TLS SNI and certificate
hostname checks. Resolve afresh and revalidate every redirect, including same-host
redirects. Preserve bounded resolver threads/watchdog cancellation.

Recommended fallback: sequential maximum two addresses per hop, maximum six
socket attempts over the whole fetch, and a five-second per-address cap through
connection/header establishment; accepted body reads use the remaining hop
budget. All work stays
inside the existing 15-second per-hop and 30-second total deadlines. DNS,
cooldown waits, fallback, redirects and body reads consume those same deadlines.
Keep three redirects and 2 MiB compressed/decoded body limits. Candidate order
is deterministic with bounded A/AAAA diversity; no hardcoded CDN address.

Track connect, TLS, headers and body stages. Retry another validated candidate
only for transport failures before accepted response headers and with budget
remaining; certificate identity/validation errors fail closed. Never retry an
HTTP 403/999/challenge or valid response through alternate IPs. Partial/truncated
bodies are discarded and surfaced, not combined or parsed as complete. Durable
worker retries keep existing bounded backoff; no nested retry amplification.
Host reservation/cooldown and safe attempt accounting cover every actual attempt;
the implementation must reconcile this with the current `before_request` seam.

## JavaScript shells and optional rendering

Order: existing official/public API and exact structured/embedded data → coherent
HTML → supported exact public data adapter → optional local renderer. A shell
needs an explicit signature/absence-of-content test; an arbitrary extraction
failure is not proof rendering will help. Unknown cases stay unsupported.
Known embedded field paths and API selectors must prove requested job ID/slug,
locale and full restrictions. No recursive search for any JSON `description`,
broad endpoint guessing or arbitrary script execution to discover an endpoint.

The owner selected **include optional local rendering**. This authorizes its
place in the plan, not implementation, browser installation or deployment.
There is currently no renderer runtime/config dependency. First produce a local
feasibility/security report with a tested deployment topology and dependency/size
inventory. Prefer a separate unprivileged renderer process/container whose only
egress is a policy proxy/pinned fetch boundary; default-deny every non-proxy
egress path, including direct UDP/QUIC and WebRTC/STUN/TURN. Browser route callbacks alone do
not prove SSRF containment. The boundary must cover initial/nested navigations,
redirects, scripts, subresources, fetch/XHR, WebSocket, service workers, downloads,
private/mixed DNS and rebinding, with original-host TLS verification preserved.

Recommended initial proof budget: one fresh page/context, one renderer globally,
15 seconds rendering within the shared 30-second retrieval deadline, 50 requests,
8 MiB total wire/decoded content, 2 MiB final DOM, one CPU and 512 MiB memory.
Block downloads, service workers, WebSocket, non-HTTP(S), local files and inherited
credentials/cookies; no persistent profiles. Per-host limits and cancellation
must extend across the proxy. These caps are acceptance hypotheses to measure,
not verified hardware sizing. If safe egress, OS sandbox or budgets cannot be
demonstrated on the supported Docker host, stop: keep rendering disabled and
report `renderer_unavailable`/`render_required` without weakening safety. A
passing report must define the concrete renderer interface/config/build changes
before a separately scoped implementation task; no finalized API is assumed now.

## Visibility, evaluation and rollout

Extend `matcher.feed.retrieval_states()` and dashboard rendering to distinguish
discovery, connect/TLS/header/body timeout, partial response, blocked/login,
missing description, unsupported extraction, render required/unavailable,
scheduled retry and removed/stale bindings from AI scoring. Safe metadata:
stage, code, sanitized target, retry eligibility/date, attempt count and extractor
version. Keep exact public provenance available privately; omit credentials,
query secrets, page bodies and stack traces from operational messages.

Use synthetic fixtures derived from captured *structure*, never real personal
post/comment text in Git. Add held-out sites/layouts and negative pages before
adjusting detection rules. Require no identity/author-scope false acceptance, no
merged roles or omitted seeded restrictions in the deterministic corpus. Report
coverage separately for discovered URLs, transport, exact complete extraction
and downstream settlement, including blocked/unknown outcomes. Measure sample
sizes, precision/recall against manual labels, p50/p95 total and per-stage latency,
attempts, bytes and renderer CPU/RAM. The proposed 95%-within-30-seconds target
remains unproven; timeouts and blocked results cannot count as recovered jobs.

Any later authorized rollout: fresh isolated checks and backup restoration,
consumer-first v1/v2 compatibility, coordinated drain, migrations and service
recreate; enable core phases, canary renderer separately. Dry-run selective
replay identifies only affected **current matcher-owned source** references/
generations and explicit failure classes, with finite batch/run limits and
`notify=false`. Reject custom/owner-request references at selection and apply;
never inspect bot-owned tables. Recheck matcher-owned current heads in the
mutation transaction and use normal durable outbox paths. Custom replay is
deferred. No global
history import, cursor reset, digest advancement or duplicate urgent alerts.
Rollback disables new producers/renderer, drains v2 messages and retains additive
tables/history; do not run an old consumer against outstanding v2 events.
