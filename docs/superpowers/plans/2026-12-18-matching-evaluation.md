# Matching Evaluation Implementation Plan

**Goal** Compare two digest routing policies against the same stored assessments and owner labels.

**Spec** Follow sections 7 and 11 of `job-watcher-spec.md` and the approved local evaluator design from the owner discussion.

**Architecture** Capture a versioned snapshot through the bot's own read-only database connection. Run comparisons offline with the production routing functions. Keep the owner labels separate from the captured assessments so stale labels fail validation when an assessment version changes.

**Model routing** Repository target for this implementation is `gpt-6.1-sol`, medium effort. The active session implements the task directly without delegation or a model switch.

- [x] Add regression coverage for losing an `apply` label, recovering a `review` label, suppressing a `skip` label, hard blockers, and labels for a missing revision.
- [x] Implement `scripts/evaluate_matching.py` with `capture` and `compare` commands. Freeze active profile weights, thresholds, digest policy and the fields used for routing.
- [x] Add a synthetic fixture and a runnable example to the operations guide. Keep personal snapshots, labels and reports under ignored paths.
- [x] Run the synthetic comparison and a local comparison using private labels. Validate the dry run without changing live settings or requesting inference.
