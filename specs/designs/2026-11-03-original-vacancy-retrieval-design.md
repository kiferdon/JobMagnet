# Telegram-first vacancy triage and original retrieval

Status: owner agreed the short brief with the refinements below; implementation authorized.

## Agreed behavior

The owner's latest five-point response replaces the earlier local-only Telegram
choice. Inspect text from explicitly enabled Telegram sources first; identify a
single vacancy, several vacancies/digest, advertisement/other, linked vacancy, or
an uncertain case. Run conservative local checks before expensive work. Missing
keywords, salary, geography, experience or an incomplete post never justify
rejecting a possible vacancy. Uncertain cases continue through assessment.

Use a sufficiently informative single-job post directly for the existing combined
AI screening/evaluation. Linked vacancies normally use the full linked description.
If retrieval fails, preserve the job and a useful source-post assessment when possible,
explicitly marking the incomplete evidence and retrieval error. An incomplete linked
fallback cannot be presented as a fully verified strong match or automatic CV context.

Split digests into distinct opportunities. Most digest links repeat jobs already
seen individually: compare canonical vacancy/source-post links and reuse the current
vacancy, description and valid result before another fetch or AI call. Keep both
the original Telegram link and the job/application link. Descriptive errors are
required; a blocked fetch is not a rejected vacancy or proof of a useless source.

## Priority evidence and acceptance

The source audit covered all 20 enabled sources, up to
20 recent messages each: 396 usable messages, four protected/TTL skips, 150 link
domains, and 262 posts with external candidate links. Counts include repeats,
contacts, ads and multi-job digests, not only unique vacancies.

First prove coverage for InGameJob (487 links), LinkedIn (372 plus 20 lnkd.in),
Telegram links/text (235 t.me links), and WantApply (115). InGameJob redirects,
LinkedIn jobs versus hiring posts, Telegram post references versus contacts, and
WantApply denial responses need explicit cases. HTTP 200 or a class named after
an adapter is not proof of supported descriptions. Record current successes and
concrete failures per target and per source. Keep blocked/unavailable pages visible.

Use shared structured extraction and public ATS APIs for the long tail, including
Greenhouse, Ashby, Lever, GetMatch, GameJobs, Workew and Teletype where functional.
Do not substitute easier small-site coverage for the four priority targets.

## Architecture

Preserve service database ownership and versioned durable events. Matcher owns
local triage, derived opportunities, canonical link associations, admission and
matching. Web-reader owns external HTTP retrieval, host cooldowns and fetch caches.
Telegram-reader retains its exclusive account session and resolves allowed Telegram
post references when required; contact links and bot-start links are never commands.

Add explicit typed content origins for Telegram posts and original pages, retaining
legacy Hirify contracts/cache compatibility. Never relabel Telegram content as an API
or independent web-page response. Owner source enablement and source restrictions
remain explicit; routine reading does not require repetitive website approval prompts.
No blanket publisher-consent or legal-compliance assertion is made by a runtime flag.
Continue refusing protected/TTL content and preserve credentials/session isolation.

For multi-job parents, persist deterministic child slots and an exact parent revision.
Children are internal matcher opportunities, not fake Telegram messages inserted into
the reader's message table. Original single-job posts and later digest references to
the same canonical link share a vacancy identity. Root containers must not become
extra scored vacancies or inflate source usefulness. A child-set snapshot/removal
fence prevents stale fetches/results from reviving removed links; other current
sources for the same job remain valid. No source cursor resets or historical audit
imports. Explicit retained backfill is bounded and does not emit urgent old alerts.

## Retrieval and conservative routing

Extract URLs/entities and classify common formats locally. Resolve only known job
links, source-post references and checked redirect chains; do not crawl arbitrary
news, profiles, company homepages, training pages or contact forms as vacancies.
Ambiguous multi-job text stays visible instead of silently selecting the first job.
Use AI structural triage only when local segmentation cannot determine safe exact
source spans, under the existing model/budget; normal single/link/digest cases must
not add a separate AI call. Validated exact spans become independent job inputs.

Follow linked pages with an honest client identity. Prefer a documented public
API or JobPosting JSON-LD, then a tested site-specific job/article extractor.
Select the requested job from graphs/arrays and ignore duplicate markup/related
jobs. Public LinkedIn guest-job pages may be handled without a logged-in session;
hiring posts follow an explicit employer-job link where available. Authentication,
CAPTCHA and access-denied responses have descriptive outcomes, not bypasses.

Only web-reader performs external HTTP. Allow public HTTP(S) on standard ports,
reject embedded credentials/private or mixed DNS answers, pin the validated public
address while verifying the TLS hostname, and revalidate each redirect. Forward no
Telegram/Hirify cookies or credentials. Bound time, redirects, compressed/decoded
response size and MIME types. Respect rate limits/cooldowns and retry-after. One
host or a Hirify account gate must not pause unrelated retrieval jobs.

Proposed validated defaults: 15-second network timeout, three redirects, 2 MiB
decoded response, one in-flight request per host, two globally, two-second minimum
host interval, 24-hour description cache. Large digests are paged, not silently
truncated to the first N jobs. Never truncate away description restrictions.

## Deduplication, edits and tokens

Normalize known tracking parameters and recognized job URL aliases while preserving
identity-bearing parameters. Numeric Telegram post links differ from usernames/
contacts. Do not merge jobs using an arbitrary cross-site canonical tag. Verified
redirect aliases can share the same job. Repeated digest links reuse results when
content/profile/rule versions still match; genuine changes and explicit reprocess
can refresh them. Preserve existing future-only feedback behavior.

Cache retrieval separately from source-publication provenance. Cache fingerprints
include every source-derived field supplied to AI. Keep existing exact-content result
reuse, conservative admission, combined screening/evaluation and five-item batches.
Do not spend AI calls on URL extraction or routine HTML field selection. Report
actual usage and latency; no percentage savings or processing latency is assumed.

## Outcomes and downstream contracts

Distinguish cached/reused, pending retrieval, using source-post fallback, reference
outside allowlist, access/login/CAPTCHA required, rate-limited, not found, timeout,
TLS/DNS failure, oversized/unsupported body, missing description, ambiguous job/page
and incomplete source text. Include the failing site and actionable explanation;
exclude credentials, private paths, response bodies and stack traces from UI/logs.

Keep raw-post counts separate from unique discovered/settled opportunities, so a
repeated digest does not inflate evaluated jobs, ranking or token attribution.
Blocked/incomplete cases stay outside the usefulness denominator. Preserve advisory
source removal, source links, delivery fences, quiet hours and digest schedule state.

Extend application-writer source references/context/request versions for the new
origins without changing old contracts or ArtifactStore boundaries. Pin exact
content hashes; incomplete or stale content must not yield an authoritative CV
context. Keep candidate facts and profiles independent of untrusted source text.

## Verification and delivery

Synthetic TDD cases cover triage uncertainty/mixed ads, canonical links and digest
reuse, HTTP/DNS/redirect safety, structured/HTML/API extraction, multi-job partial
failures and text spans, edits/removals/out-of-order events, content/cache/policy
versions, legacy contracts, application contexts and source-statistic units.
Run full lint/unit checks, fresh isolated infrastructure acceptance and migration
backup restoration before live activation. Verify all priority targets with current
live samples, reporting honest blocked cases and fallback provenance. Preserve
unrelated work. No automatic applications, purchases, CAPTCHA bypass, arbitrary
Telegram joins/bot commands, OCR or attachment interpretation.
