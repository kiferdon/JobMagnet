# Development workflow for evals

- Document the owner-approved sequence in `AGENTS.md` and the operations guide.
  Plan the tests and evals from the prompt, use TDD for behavior changes,
  implement, test, evaluate, and commit locally. Share the commit and results
  for owner verification and explicit push approval.
- Reuse ordinary unittest discovery and strengthen the matching fixture's
  baseline and candidate assertions. Remove the earlier local push hook.
- Run ordinary unittest discovery, lint the changed test, and check the Git diff.
- Repository model target for workflow planning is `gpt-6.1-sol` with high
  effort, and medium effort for implementation and verification. The active
  session does this work directly without a model switch.
