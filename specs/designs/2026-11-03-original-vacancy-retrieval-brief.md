# Vacancy retrieval — short decision brief

Owner agreed points 1–5 with Telegram-text-first triage and link-based digest reuse.
The longer design is implementation detail, not evidence that a website already works.

## 1. Prioritize the sources actually encountered

| Target | Observed link occurrences | Proof so far | Required before calling it supported |
| --- | ---: | --- | --- |
| InGameJob | 487 | Redirect observed; follow-up transport failure | Extract real descriptions through its normal URL/redirect path and verify several representative jobs |
| LinkedIn | 372, plus 20 `lnkd.in` links | No working production retrieval demonstrated | Demonstrate a working public retrieval route or verified original-employer destination; distinguish jobs and hiring posts; report inaccessible records honestly |
| Telegram | 235 `t.me` links | All 20 configured channel/bot sources are collectable | Distinguish vacancy posts, post references and contact/profile links; explicitly decide whether post text may enter AI |
| WantApply | 115 | A representative GET returned HTTP 403 | Establish a working retrieval method and test representative vacancies; otherwise report blocked, not supported |

These counts include repeats and digests. Also measure unique job links, relevant
vacancies, successful description retrieval and per-channel coverage. A source
must not be labelled supported merely because a request returned HTTP 200.

Work on these four targets before presenting smaller ATS adapters as sufficient
coverage. Public ATS APIs and structured job data remain shared infrastructure,
not substitutes for proving that the priority targets work.

## 2. Main content choice

The owner explicitly replaced the earlier local-only choice. Inspect Telegram post
text first, identify single/multiple/linked jobs or ads/other, and perform conservative
local checks. Uncertain cases continue. Use sufficient single-job text for AI;
follow job links for full descriptions. Describe retrieval failures and incomplete
fallback evidence explicitly instead of dropping the job. Protected/TTL content
remains excluded; source enablement is an owner choice, not a legal certificate.

## 3. One vacancy per opportunity, even inside a digest

Split multi-job posts into separate opportunities. Retain the Telegram post link
and each original job link. Edits/removals must update the right opportunity;
late results cannot revive an obsolete version. A digest repeating an already
analyzed canonical vacancy/source-post link reuses that job and valid result
before another fetch or AI call.

## 4. Spend less on processing

Use conservative local rules, cache fetched descriptions, deduplicate exact
reposts, then use the existing combined AI screening/evaluation call. Do not add
AI calls for extracting URLs or identifying HTML fields. Short or uncertain jobs
stay available for assessment; missing information alone is not a rejection.

## 5. Show evidence instead of another hidden prerequisite

Report per source/site: sampled and unique links, extracted descriptions, locally
processed posts, AI-evaluated jobs, failures and why they failed. A blocked fetch
must not make the vacancy or its source appear unsuitable. No automatic source
removal, applications, purchases, CAPTCHA bypass or silent authentication work.

Hirify recovery is already complete. The new retrieval pipeline is authorized for implementation; the audit is not
an implemented retrieval feature.
