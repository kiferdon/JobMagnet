# Resume language variants

**Status:** proposal. The owner approved the direction and the start-year role IDs on
2026-11-26; implementation is not yet authorized. The
[implementation plan](../plans/2026-11-26-resume-language-variants.md) names tasks and checks.

This extends the [custom job CV design](2026-11-11-custom-job-cv-design.md). The resume type
(job family) and the resume language are chosen independently. Every family template must be
usable in every supported language without maintaining a hand-made copy per language.

## Problem

A template is registered for one language (`TemplateRegistration.language`). When the owner
switches a preparation session to another language, the bot looks for a template of the same
family in that language. `hft` exists only in English, so a Russian HFT resume cannot be made.

Duplicating each template per language (N families × M languages) makes copies drift: a layout
change must be repeated in every copy.

Tailoring already regenerates every bound fragment (summary, experience bullets, skills) from
confirmed facts in the requested language. What differs between `cpp-en` and `cpp-ru` is only
the fixed, unbound text:

- the language preamble and compiler (`pdflatex` + `inputenc` vs `xelatex` + `polyglossia`
  + fonts);
- the name;
- section headings, job titles, locations, "Remote", the education line;
- skill category labels.

This text is the same for all families. It depends on the language, not on the family.

## Approach

N family layouts plus one owner phrasebook replace N × M templates.

1. **Master template.** One registered template per family (`cpp`, `gamedev`, `hft`), in any
   supported language. It owns layout, roles, bindings and reference content size.
2. **Phrasebook.** One private owner file holding the language-dependent fixed text for all
   templates: preamble and compiler per language, and phrase equivalents across languages.
3. **Language variant.** A deterministic, AI-free derivation of a master snapshot into another
   language, stored as an ordinary `TemplateSnapshot` with the same `template_id` and `version`
   and a different `language`. Tailoring, review, compilation and delivery use it unchanged.

No model call is added. Per-resume AI usage is unchanged because tailoring already writes all
bound text in the selected language.

## Phrasebook

Private, untracked, owner-edited: `private/resumes/phrasebook.json`, configured as
`writer.phrasebook_file` (like `experience_file`). Tests use a synthetic fixture only.

```json
{
  "phrasebook_version": 1,
  "languages": {
    "en": {"compiler": "pdflatex", "preamble": "\\usepackage[utf8]{inputenc}\n..."},
    "ru": {"compiler": "xelatex", "preamble": "\\usepackage{fontspec}\n\\usepackage{polyglossia}\n..."}
  },
  "phrases": [
    {"en": "Work experience", "ru": "Опыт работы"},
    {"en": "Senior C++ Software Engineer", "ru": "Senior C++ Разработчик"},
    {"en": "Remote", "ru": "Удалённо"},
    {"en": "Present", "ru": "н.в."},
    {"en": "Alex Sample", "ru": "Алекс Примеров"}
  ],
  "keep": ["Sample Games", "Example Studio, a Sample Company", "Example Works", "C++", "LinkedIn"]
}
```

Validation (pydantic, `extra=forbid`):

- Every phrase defines every language listed in `languages`.
- No duplicate source text per language.
- Phrases are plain text and contain no LaTeX commands.
- Bounded sizes: at most 500 phrases, 300 characters per phrase, 8 KiB per preamble.

The preamble is owner-authored trusted LaTeX, exactly like a template bundle. Phrases are plain
text and are matched against their LaTeX-escaped form (`C\# Software Engineer`).

The name is one ordinary phrase pair; it is the same in every resume of a language.

A phrase may carry `"scope": "header"`. It then applies only to the visible header (from
`\begin{document}` to the first `\section`) and overrides a general phrase with the same
source text. This lets the header show a country while an experience entry retains
the full city and country. Phrases are plain text: characters such as `#` and `&` are
escaped when applied (`C# Software Engineer` matches `C\# Software Engineer`).

## Master template markers

A master marks its language-dependent preamble once:

```latex
% jm:language-preamble:begin
\usepackage[utf8]{inputenc}
% jm:language-preamble:end
```

Registration of a master rejects a missing, duplicated or unbalanced marker pair.

## Deriving a variant

`application_writer localize-template <template_id> <version> <language>` reads the registered
master snapshot (including manually added bindings) and the phrasebook, then:

1. Replaces the marked preamble with the target language preamble and sets the compiler from
   the phrasebook.
2. Replaces phrases in **fixed text only**. Excluded:
   - binding spans;
   - the preamble region;
   - LaTeX command names;
   - URL arguments (`\href` first argument, `\url`).

   Matching is longest phrase first, on the escaped form, at word boundaries.
3. Recomputes binding offsets. Binding IDs, kinds, scope IDs and experience-entry order stay
   those of the master. Registration asserts the same number and order of experience entries.
4. Marks every binding as required (`required_bindings` = all binding IDs), because reference
   text stays in the master language and must never reach the output untranslated.
   Optionally, `--bindings FILE` supplies owner-written reference text in the target language
   for every binding (`{"bindings": {"<id>": "<LaTeX fragment>"}}`; all IDs, matching kind).
   The variant then holds that text, keeps the master's `required_bindings` and records the
   file hash in `derived_from.bindings_sha256`, so the unmodified variant is a finished CV.
5. Runs the **completeness check**. It extracts the plain fixed text and fails with
   `untranslated_fixed_text` when a word in the wrong script remains and is not covered by
   `keep`: Latin words for `ru`, Cyrillic words for `en`. The error lists the offending words so
   the owner can extend the phrasebook. It lists them only to the owner's terminal and never
   logs them.
6. Writes the snapshot with `metadata.language = <language>`, a `derived_from` record (master
   source hash and phrasebook hash) and no baseline. The catalog publishes a variant only after
   its baseline exists (already enforced for every template).

Deriving the master's own language is rejected. Re-deriving after a phrasebook change replaces
the variant snapshot and clears its baseline. Existing requests are unaffected because each
request embeds the template snapshot it was generated from.

## Baselines

Baselines are currently produced by private scripts. A supported host command replaces them:
`application_writer writer-baseline <template_id> <version> <language>`. It uses the pinned
compiler image from `config/latex-toolchain.lock.json` and records:

- `baseline_pdf`;
- `baseline_pages`;
- `baseline_overflows_pt`;
- `compiler_image_id`.

It fails on a page count above `max_pages` or `resume_missing_glyph`.

## Stable role IDs

Facts in `experience.md` attach to roles through `Scope: role:…`. Today the ID hashes the
company and the full date text. Two cases change it, and both detach facts:

- "2024 – Present" vs "2024 – н.в." across languages;
- "Present" becoming an end year when a role ends.

New rule: `role:<company-slug>-<start-year>`. For example `role:sample-games-2024` and
`role:example-studio-a-sample-company-2022`.

- `company-slug`: the plain company text, ASCII lowercase, non-alphanumeric runs collapsed to
  `-`, trimmed, at most 60 characters.
- `start-year`: the earliest four-digit year in the date argument. The end year and words such as
  "Present" are ignored.
- An explicit `% jm:role-id: <slug>-<year>` comment immediately before a `\customcventry`
  overrides the derived ID. It is required when the slug is empty (a non-Latin company name) or
  when two roles share a company and start year (a promotion). Duplicate IDs remain a
  registration error.
- Variants take scope IDs from the master, so they never depend on translated text.

**Migration.** `application_writer experience-rescope` computes the old→new map from the
registered snapshots: both IDs are derived from the same entries. It rejects any old ID that maps
to two new IDs. It then rewrites only the `Scope:` lines of the inventory atomically, after a
private backup, and prints the ID mapping only (never fact text). `project:` scopes are
untouched.

Stored requests keep their embedded template and experience snapshots, so earlier resumes and
their corrections stay internally consistent.

## Template identity and selection

- A template is identified by `(template_id, version, language)`. Snapshot files become
  `<template_id>/<version>.<language>.json`. The loader falls back to `<version>.json` for
  existing single-language snapshots.
- The catalog (`application.templates.ready`) lists one `TemplateChoice` per
  `(template_id, language)` at the latest version, instead of one per `template_id`.
- `market` is removed from `TemplateRegistration` and `TemplateChoice`. Nothing selects by it:
  only the unused `recommend_template` read it, and in practice it mirrored the language. A
  different style for a market is a different layout, and therefore a separate family template.
  The removal is consumer-first: the bot first accepts and ignores `market`, then the writer
  stops sending it. Stored snapshots that contain `market` still load (the field is ignored on
  read). `recommend_template` is removed.
- In the bot, a language switch first keeps the current `template_id` in the new language, then
  falls back to the existing family match. Profile `cv_references` name family template IDs
  (`hft`) and therefore stay language-neutral.
- The hard-coded English→Russian substitutions in `merge_experience_sources` are replaced by
  phrasebook lookup with the same completeness check.

## Rollout

1. Register masters `cpp`, `gamedev` and `hft` from the current English sources, with preamble
   markers. Migrate role scopes.
2. Write the phrasebook. Derive `ru` variants and compile baselines.
3. Compare the derived `cpp`/`ru` against the existing `cpp-ru` and resolve differences in the
   phrasebook.
4. Publish the catalog. The old IDs (`cpp-en`, `cpp-ru`, `gamedev-en`, `hft-en`) leave the
   catalog but stay on disk for existing requests: an empty `retired` file in a template
   folder excludes it from the catalog.

## Non-goals

- No AI translation of templates or phrasebook; the owner writes the phrasebook. A Codex draft
  may be offered later as a separate, owner-confirmed step.
- No languages beyond `en` and `ru`. The format allows more.
- No qualification-only "constructor" resumes without a family template.
