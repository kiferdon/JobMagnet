# Health report and retrieval reliability

The task uses the repository routing for durable state and metrics with Sol high
for design and review, and Sol medium for implementation and verification.

- Keep worker retry clocks visible to the matcher with throttled progress events.
  Bound persistent deferrals and preserve the worker’s authoritative terminal outcome.
- Fit valid prompts with compact evidence rows before declaring them oversized.
  Maintain evidence IDs, critical profile policy, the configured character limit,
  and vacancy text. Batch together fitting jobs and prioritize explicit evaluations.
- Report source mix, eligibility denominators, in-flight work, stage latency,
  historical send attempts, and complete digest delivery. Keep version-one reports
  readable, and version the new matcher response. Roll out the bot before a matcher
  that emits the new response.
- Verify with isolated PostgreSQL tests, unit tests, and an aggregate prompt-size
  check. Keep external access denials and render resource limits visible.

Use the matching host worker and service from the same commit at rollout. The
read-only prompt check covered 11 previously oversized jobs. Eight fit at the
current 50,000-character cap. A 54,000-character cap fits the measured sample
with the compact representation. Provider access denials and renderer request
budget exhaustion remain visible retrieval outcomes.

The sizing follow-up uses Sol medium for implementation and verification, and
Sol high for durable queue review. Separate the multi-job and singleton budgets,
reserve based on the prompt the worker will send, and keep oversized jobs queued
with their minimum required budget. The matcher migration requeues current jobs
previously failed by the old size check. Deploy the host worker and matcher
together before enabling the separate singleton budget.
