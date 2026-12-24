# Spec-driven development and model routing

Use the existing approved specification and plans as the source of truth. Preserve
`job-watcher-spec.md`; do not replan completed tasks retroactively. For new work,
state the intended behavior, acceptance criteria, affected files, checks, and the
chosen model and effort in the task plan. Scale this description to the task;
routine work does not need extra approval gates or separate planning artifacts.

| Work | Model | Reasoning effort |
| --- | --- | --- |
| Specifications, architecture, task planning | `gpt-6.1-sol` | `high` |
| Ordinary implementation, integration, debugging, task review | `gpt-6.1-sol` | `medium` |
| Mechanical, well-specified 1–2 file changes, formatting, simple docs, file inventory, command execution | `gpt-6-luna` | `low` |
| Fallback when Luna is unavailable for that mechanical work | `gpt-6.1-sol` | `low` |
| Broad final review; risk-sensitive judgment about authorization/security, events or durable delivery, migrations, scheduling | `gpt-6.1-sol` | `high` |

Risk takes precedence over apparent size: a small scheduling or authorization
change still needs high-effort judgment. This owner policy overrides generic
skills that default to the most capable model. Do not silently substitute a
pricier model.

## Delegation

Check the live tool allowlist for the model and effort before spawning. Every
spawn must explicitly set `model`, `reasoning_effort`, and `fork_turns="none"`.
For example, an ordinary implementation task uses:

```json
{
  "task_name": "implement_scoped_change",
  "model": "gpt-6.1-sol",
  "reasoning_effort": "medium",
  "fork_turns": "none",
  "message": "Read AGENTS.md and the named approved plan. Implement only the assigned files; report acceptance criteria, checks, and blockers."
}
```

Provide a narrow file-based brief: point to the approved specification or plan,
name the owned files, describe the acceptance criteria and checks, and include
only essential context. Do not inherit full conversation history. The controller
coordinates and integrates reports without duplicating delegated implementation.
Subagents must not spawn nested subagents.

Keep a compact ledger of task, owner, model/effort, status, and validation result.
Reports should contain changed files, acceptance outcomes, checks, and blockers.
Batch related trivial edits; serialize work that overlaps files. Use one task
review and a broad final review when warranted, without duplicate reviews of the
same unchanged work. Reuse the implementer for fix loops. If repeated failures
remain unresolved, record the failing check and attempted fixes, then escalate
based on that evidence through Sol medium and then Sol high. A successful check
does not need another review solely because a more expensive model is available.

## Local configuration

The intentionally ignored `.codex/config.toml` supplies defaults for future
sessions. Reproduce it locally with this configuration if the file is absent;
preserve an existing file and its settings:

```toml
model = "gpt-6.1-sol"
model_reasoning_effort = "high"

[agents]
enabled = true
default_subagent_model = "gpt-6.1-sol"
default_subagent_reasoning_effort = "medium"
```

Defaults do not select a task role automatically. The routing instructions in
`AGENTS.md` and explicit spawn fields select the role. This file cannot change
the current primary session's model or effort. Future sessions may need the
project reopened and trusted before project settings load; CLI or UI overrides
take precedence. Keep the global `~/.codex/config.toml`, application runtime model
configuration, cached skills, and `.gitignore` unchanged for this workflow.

The official [configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference)
documents the agent defaults, and the official
[subagent configuration guide](https://learn.chatgpt.com/docs/agent-configuration/subagents)
describes explicit model/effort selection and project configuration. Available
models and accepted efforts still depend on the live session's tool allowlist.

The repository's existing Git workflow remains in force. Model routing does not
authorize publication, branch changes, or changes outside the assigned task.
