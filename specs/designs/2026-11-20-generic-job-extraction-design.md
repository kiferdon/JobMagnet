# Conservative generic extraction and LinkedIn hiring posts

Status: implementation authorized by the owner's acceptance of structured/public
API → readable content → exact-job/provenance validation → targeted adapters,
including correct handling of LinkedIn hiring posts. Planning:
`gpt-6.1-sol`, `high`. This adds new work; it does not revise completed plans or
`job-watcher-spec.md`.

## Intent and authority

Recover accessible, substantive job descriptions that existing structured and
site-specific extraction misses. An HTTP 200, a long article, a job-like URL or
an application link alone is insufficient evidence of one complete vacancy.
Keep uncertain/unavailable descriptions visible with existing named outcomes.

Follow the [original retrieval design](2026-11-03-original-vacancy-retrieval-design.md)
and [custom URL design](2026-11-11-custom-job-cv-design.md). Preserve current dirty
custom-request and MY.GAMES work, safe HTTP limits, service-owned storage,
durable/idempotent delivery and existing application contracts/ArtifactStore.
No additional paid services, AI extraction calls, login automation, CAPTCHA
bypass, deployment, production replay or Git publication are included.

## Current evidence

`job_pages.py` selects exact JSON-LD jobs, known HTML regions and a limited
embedded-data shape. ATS public APIs remain in `job_adapters.py`. Non-job
LinkedIn paths currently return candidate links or `missing_description`, even
when public post text exists. `OriginalProcessor` installs extracted jobs as
`original_page`/`complete`; matcher validates requested/redirected content keys.

Private November 20 read-only captures show:

- LinkedIn: HTTP 200, primary post plus comments sharing the same text class;
  `SocialMediaPosting.articleBody` and main-card URNs can identify the actual
  post. Requested share ID and structured activity ID may differ.
- Work With Indies: HTTP 200, meaningful job-description HTML and malformed
  JSON-LD. A malformed metadata block must not prevent safe HTML recovery.
- Mellow Radar and AI Scout: HTTP 200 JavaScript shells with only 6/8 visible
  characters and no embedded job JSON. Generic HTML extraction cannot create
  their missing content. A narrow supported public endpoint may be added only
  with actual endpoint/identity evidence; otherwise report this concrete gap.
- WantApply HTTP 403 is an access issue. The earlier LinkedIn 999 probe was a
  contact/profile URL and does not establish failure of public hiring posts.

Fixtures/captures remain under ignored `private/`; Git tests use synthetic text.
These observations prove individual page behavior, not LinkedIn discovery
coverage, permissions, launch readiness or latency.

## Approaches

1. Add one adapter per observed site. Predictable but leaves similar readable
   pages unsupported and repeats extraction rules.
2. Preserve structured/ATS and proven adapter precedence, then add a conservative
   readable-region extractor with exact-job validation, plus narrowly scoped
   LinkedIn/main-card handling. Selected: reusable coverage with bounded failure.
3. Browser rendering or model-based arbitrary-page extraction. Excluded here:
   larger operational surface and unnecessary cost/complexity for readable HTML;
   no evidence yet justifies it for the remaining JS shells.

## Extraction and admission

Keep `extract_job_page(url, body, content_type) -> JobPage`, `ParsedJob` and
`PageError` interfaces. Public API/JSON-LD exact selection and existing tested
adapters keep precedence. New generic extraction is the final HTML fallback,
not permission to ignore conflicting structured job identity or an explicit
access/challenge response.

Extract meaningful `main`, `article`, `[role=main]` and explicit description
regions. Collapse nested copies of the same region; do not treat a main and its
single nested article as two jobs. Strip navigation, headers/footers, asides,
forms/dialogs, cookie notices, hidden/aria-hidden elements, scripts/styles and
recommendations from this fallback only. Retain description paragraphs, lists,
headings, restrictions and working conditions in source order. Never combine
independent regions, select the longest arbitrary body, truncate descriptions,
or use an Open Graph/meta description alone.

The generic validator requires a unique job title/hiring subject and substantive
description evidence within that same scope: duties, requirements/skills or
employment conditions, with at least two independent evidence groups and
meaningful prose beyond a title/contact/Apply label. English and Russian
fixtures pin these conservative routing signals; missing evidence yields
`missing_description`, never a suitability rejection. Job-like path names alone
do not validate text. Negative article/event/contact/profile, listing and
truncation/login signals take precedence over generic admission. Avoid depending
on the matcher's narrow profession vocabulary: arbitrary real roles can qualify.

Multiple distinct role descriptions are `ambiguous_job` unless the existing
listing path can return individually verified job links without merged content.
Related-job links outside the selected description must not replace a missing
requested job. Identity-bearing query parameters remain significant; canonical
tags, guessed company names and descriptions for another job are not evidence.

Use `source_kind="generic_html"` for the generic fallback. A narrow Work With
Indies detail adapter is justified if its actual markup needs more scoping than
the shared description-region logic supplies. Embedded public page data is
allowed only through known field paths with exact requested-job identity and
existing response/depth bounds; never recursively select any JSON `description`,
execute JavaScript, or fetch arbitrary discovered endpoints.

## LinkedIn posts and external links

Treat LinkedIn Jobs and ordinary posts separately. Recognize explicit public
`/posts/` and supported `/feed/update/urn:li:activity:…` post shapes; do not send
`/in/`, `/company/`, authentication or arbitrary LinkedIn pages down this branch.
Filter these profile/contact links during local candidate admission as well as
inside page parsing, without changing canonical URL normalization semantics.

Select the primary activity card associated with the requested post. Bind its
declared activity/share URNs to the URL identifier; a share URL can match the
card's attributed share URN while structured `@id` matches its activity URN.
Identity mismatch/duplicate conflicting primary cards fails conservatively.
The canonical tag is never a verified alias. Scope visible post text and anchors
to that card, excluding comments, author/profile blocks and recommendations.
Structured `SocialMediaPosting.articleBody` is an optional exact-card source,
not permission to search comment objects or unrelated graph entries. A generic
`articleBody` on an editorial article is not a job.

Explicit employer/job links in the selected post use existing `listing` routing
to separately retrieved originals. Include ordinary job-context Apply/Vacancy
anchors on otherwise unfamiliar public paths; exclude website/homepage, article,
event, profile, email/phone/contact and unrelated-card links. LinkedIn redirect
wrappers require exactly one valid public HTTP(S) destination; `lnkd.in` stays a
candidate whose real redirect is checked by safe HTTP. Parser extraction does
not establish network safety. Every actual hop retains DNS/TLS/address checks,
limits and host scheduling. Multiple links remain separate job opportunities;
never silently select the first.

Without an eligible external job link, accept the exact post itself when it
contains an untruncated, substantive single-job description meeting the validator.
Use `original_page`, `quality="complete"`, `adapter="linkedin_post"`, and that
requested/verified final post URL as the key and job URL. Here complete means the
complete job description delivered at that post, not verified employer authorship
or an independently fetched employer listing. Existing source/parent references
continue to describe the originating observation; never fabricate a Telegram
publication or LinkedIn author identity. Adapter plus exact URL distinguishes
post evidence from employer originals without changing wire schemas.

Brief announcements, jobs that require unavailable continuation, mixed-role
roundups and contact-only posts remain named retrieval failures. Optional sign-in
widgets do not hide a complete public description; a login/challenge-only page
does not become a job. External-link posts continue to prefer the external full
description. Retaining incomplete LinkedIn post text as a new partial fallback
is outside this change: no relabeling as complete, new origin or weakened CV
quality contract. Report that limitation when its external target is unavailable.

## Acceptance and validation

Synthetic regressions prove readable-content recovery, complete restrictions,
exact identity, query isolation, multi-job refusal, article/event/profile/contact
rejection, safe redirect handoff and separate LinkedIn card/structured identity
and comment-scope checks. Preserve existing JSON-LD/ATS/MY.GAMES behavior and
custom-owner/cache provenance. A retrieved direct complete post follows the
existing matching/context contracts; incomplete posts never produce content or
CV context. No whole digest body is assigned to its children.

Run focused red/green unittest cases, the full warning-as-error suite, Ruff and
fresh isolated integration for worker/cache/event-path changes. Private captured
and bounded live smoke checks report extraction, exact identity, meaningful text
and excluded page furniture for each representative target. Each Mellow target
must either have proven recovery through a safe supported source or an explicit
JS-shell limitation; HTTP 200 alone never counts as recovery. No claims about
overall waiting-card recovery, LinkedIn coverage or 30-second latency follow from
these representative checks.
