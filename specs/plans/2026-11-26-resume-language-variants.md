# Resume Language Variants Implementation Plan

> **For agentic workers:** follow `AGENTS.md` and `specs/model-routing.md`. This plan does not
> authorize commits, publication or changes to the live install beyond the owner-run rollout in
> Task L6.

**Goal:** every family template (`cpp`, `gamedev`, `hft`) is usable in both `en` and `ru`,
derived deterministically from one master and an owner phrasebook, with role IDs that survive
language changes and ended roles.

**Design:** [resume language variants](../designs/2026-11-26-resume-language-variants-design.md).

## Global constraints

- No new model calls; per-resume AI usage stays unchanged.
- Synthetic fixtures only in Git. The phrasebook, templates, `experience.md` and the name stay in
  `private/`.
- Phrase lists, fact text and resume content never appear in logs or command output. Commands
  print IDs, counts and error codes only. The exception is the owner-terminal list of
  untranslated words in L3.
- Existing requests keep their embedded template and experience snapshots. No stored request is
  rewritten.
- `market` removal is consumer-first: the bot accepts and ignores the field before the writer stops
  sending it.
- Service-owned schemas; no cross-service table access.

## Tasks

| Task | Model / effort | Files | Exit evidence |
| --- | --- | --- | --- |
| L1. Stable role IDs and inventory rescope | `gpt-6.1-sol` / `high` (owner-data migration) | `application_writer/experience_layout.py` (`role_scope`, `% jm:role-id:` override), new `application_writer/rescope.py`, `cli.py` (`experience-rescope`), `tests/unit/test_resume_inputs.py`, new `tests/unit/test_rescope.py` | `role:<slug>-<start-year>`; "Present", "н.в." and end-year changes keep the ID; promotion in the same year and an empty slug require the marker; duplicates are rejected; rescope maps old→new from snapshots, rejects one-to-many, rewrites only `Scope:` lines atomically after a private backup, is idempotent, and prints only IDs |
| L2. Phrasebook contract and config | `gpt-6.1-sol` / `medium` | new `application_writer/phrasebook.py`, `config_writer.py` (`phrasebook_file`), no container path (the phrasebook is used only by host commands), `tests/fixtures/phrasebook.json`, new `tests/unit/test_phrasebook.py` | Validation per design (all languages per phrase, no duplicates, no LaTeX in phrases, size bounds, `extra=forbid`); private regular file required (as for `experience.md`); the hash is recorded |
| L3. Master markers, variant derivation and completeness check | `gpt-6.1-sol` / `medium` | new `application_writer/localization.py`, `templates.py` (preamble marker validation, `derived_from`), `experience_layout.py` (replace the hard-coded dictionary with phrasebook lookup), `cli.py` (`localize-template`), new `tests/unit/test_localization.py` | Synthetic en master → ru variant and ru master → en variant; manual bindings preserved with shifted offsets; IDs, kinds and scope IDs equal to the master's; every binding required; URLs, command names, bindings and preamble untouched; longest-match and word-boundary cases; `untranslated_fixed_text` lists offending words and `keep` suppresses them; same-language derivation rejected; output is deterministic (same input bytes produce the same hash) |
| L4. Template identity, catalog and bot selection | `gpt-6.1-sol` / `medium`; contract review `gpt-6.1-sol` / `high` | `contracts/applications.py` (`market` removed; ignored on read), `templates.py` (`market` removed, ignored in stored snapshots; remove `recommend_template` and its test in `tests/unit/test_resume_inputs.py`), `repository.py` (`_template` path with language and fallback), `catalog.py` (latest per `(template_id, language)`), `cli.py` (`register-template` and `templates` listing), `telegram_bot/preparation.py` (language switch keeps `template_id`), tests in `tests/unit` and `tests/integration/test_application_writer.py` | Old `<version>.json` snapshots still load; two languages of one ID are both published; the bot consumes a catalog with and without `market`; old snapshots containing `market` load; a language switch on `hft` selects `hft`/`ru`; mismatched language is still rejected by `_template`; event schema compatibility test |
| L5. Supported baseline command | `gpt-6.1-sol` / `medium` | new `application_writer/baseline.py`, `cli.py` (`writer-baseline`), new `tests/unit/test_baseline.py` with a fake compile runner | Uses the image from `config/latex-toolchain.lock.json`; records PDF artifact, pages, overflows and image ID; refuses an unlocked image, page overflow or missing glyph; the catalog skips a variant without a baseline |
| L6. Docs and owner-run rollout | docs and commands `gpt-6-luna` / `low`; comparison `gpt-6.1-sol` / `medium` | `docs/operations.md` (writer section: phrasebook, `localize-template`, `writer-baseline`, `experience-rescope`); private files only for the rollout | Masters `cpp`, `gamedev`, `hft` registered with markers; inventory rescoped (backup kept); owner-reviewed phrasebook; `ru` and `en` variants derived and baselined; derived `cpp`/`ru` compared against existing `cpp-ru` (differences resolved in the phrasebook); catalog published; one live `hft`/`ru` resume generated end to end and checked by the owner |

Dependencies: L1 and L2 can run in parallel. L3 needs L1 and L2. L4 is independent of L3.
L5 needs L4. L6 needs all of them.

**Owner gate before L6:** review the phrasebook content (including the name) and the printed
role-ID mapping before the rescope is applied.

## Acceptance checks (all tasks)

- `.venv/bin/python -W error -m unittest discover -s tests -v`; `ruff check .`;
  `ruff format --check .`.
- L4, L5: `python3 scripts/run_integration.py` on a Docker-accessible host (real
  PostgreSQL/RabbitMQ, LaTeX compilation of a synthetic en master and its derived ru variant).
- One broad `gpt-6.1-sol` / `high` review after L5, covering the event contract, owner-data
  migration and untrusted-input boundaries. No repeated reviews of unchanged work.

## Execution ledger

| Task | Executed by | Status | Validation |
| --- | --- | --- | --- |
| L1–L5 | Claude Opus 5.5 (owner's Claude Code session, single agent, no delegation) | implemented | Unit suite and Ruff; real `xelatex` baseline and generation compile of a synthetic en master and its derived ru variant with the locked compiler image; isolated `run_integration.py`: all container suites passed (531 integration, 858 unit, compiler); the final live-overlay stage could not create `jm-egress` while the live install was running |
| L6 docs | same | done | `docs/operations.md` writer section |
| Host commands after rebase on `origin/main` | same | done | Writer file commands skip database settings; `experience-rescope --apply` reports `restart_writer` because the live writer bind-mounts `experience.md` |
| L6 rollout | owner | pending owner gate | — |

The routed Sol/Luna models were not used because this session runs on Claude. No
task was delegated.
