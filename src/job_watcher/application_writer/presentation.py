"""Trusted layout occupancy and conservative skills-category normalization.

Layout language names describe occupied categories, never candidate evidence.
Only standalone list items are removed; embedded claims require review.
"""

import re

from .latex_intake import balanced_group, plain_latex, scan_latex

PRESENTATION_POLICY_VERSION = "skills-languages-v2"
_LANGUAGE_LABELS = {"languages", "programming languages", "языки", "языки программирования"}
_CORE_LABELS = {"core", "development", "core skills", "development skills", "разработка"}
_LANGUAGE_TOKEN = re.compile(
    r"(?<![\w+#])(?:C\+\+(?:\s*(?:98|03|11|14|17|20|23|26))?|C[#♯]|"
    r"Python|JavaScript|TypeScript|Java|Kotlin|Rust|Go|Swift|Ruby|PHP|Scala|C)(?![\w+#])",
    re.IGNORECASE,
)
_CANONICAL = {
    name.casefold(): name
    for name in (
        "Python",
        "JavaScript",
        "TypeScript",
        "Java",
        "Kotlin",
        "Rust",
        "Go",
        "Swift",
        "Ruby",
        "PHP",
        "Scala",
        "C",
    )
}
_SEPARATORS = re.compile(r"[,;|•·\n]+\s*")
_CPP_VERSION = r"`?C\+\+\s*(?P<version>98|03|11|14|17|20|23|26)`?"
_CPP_LABEL = r"`?C\+\+`?"
_SKILLS_TARGET = r"(?: in (?:the )?(?:skills|(?:programming )?languages)(?: section| list| row)?)"
_RESUME_TARGET = rf"(?:{_SKILLS_TARGET}| in (?:the )?(?:generated )?(?:CV|resume|résumé))"
_CPP_WORDING_REQUESTS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        rf"(?:please\s+)?(?:replace|change) {_CPP_VERSION} (?:with|to) {_CPP_LABEL}{_RESUME_TARGET}?",
        rf"(?:please\s+)?(?:name|use|write) {_CPP_LABEL},? (?:not|instead of) {_CPP_VERSION}{_SKILLS_TARGET}?",
        rf"there is still {_CPP_VERSION}{_SKILLS_TARGET}",
        rf"{_CPP_VERSION}\s*(?:→|->)\s*{_CPP_LABEL}{_SKILLS_TARGET}?",
        rf"(?:замени|заменить) {_CPP_VERSION} на {_CPP_LABEL}"
        r"(?: в (?:навыках|резюме|списке языков программирования))?",
    )
)


def _canonical(token):
    if token.casefold().startswith("c++"):
        return "C++"
    if token.casefold() in {"c#", "c♯"}:
        return "C#"
    return _CANONICAL[token.casefold()]


def _languages(text):
    return list(dict.fromkeys(_canonical(match[0]) for match in _LANGUAGE_TOKEN.finditer(text)))


def _rows(source, bindings=()):
    """Read the same grouped Skills rows that registration recognizes.

    An adjacent bold word elsewhere in a document is not a skills category.
    This also sees fixed rows which registration intentionally left unbound.
    """
    spans = scan_latex(source)
    document = next(
        (
            span
            for span in spans
            if span.command == "begin"
            and span.arguments
            and source[slice(*span.arguments[0])] == "document"
        ),
        None,
    )
    if document is None:
        return []
    document_end = next(
        (
            span.start
            for span in spans
            if span.command == "end"
            and span.arguments
            and source[slice(*span.arguments[0])] == "document"
        ),
        len(source),
    )
    sections = [
        span
        for span in spans
        if span.command == "section"
        and span.arguments
        and document.end <= span.start < document_end
    ]
    rows = []
    for number, section in enumerate(sections):
        if plain_latex(source[slice(*section.arguments[0])]).casefold() not in {"skills", "навыки"}:
            continue
        end = sections[number + 1].start if number + 1 < len(sections) else document_end
        cursor = section.arguments[0][1] + 1
        while cursor < end:
            if source[cursor] != "{":
                cursor += 1
                continue
            (start, stop), cursor = balanced_group(source, cursor)
            bold = [
                s for s in scan_latex(source[start:stop]) if s.command == "textbf" and s.arguments
            ]
            if len(bold) != 1:
                continue
            heading = bold[0]
            label = plain_latex(
                source[start + heading.arguments[0][0] : start + heading.arguments[0][1]]
            ).rstrip(": ")
            content_start = start + heading.arguments[0][1] + 1
            while content_start < stop and source[content_start] in " :\t\n":
                content_start += 1
            binding = next((b for b in bindings if content_start <= b.start < stop), None)
            rows.append(
                dict(
                    label=label,
                    binding_id=binding.id if binding else None,
                    content_span=(content_start, stop),
                    fixed_languages=[]
                    if binding
                    else _languages(plain_latex(source[content_start:stop])),
                )
            )
    return rows


def presentation_context(template):
    rows = _rows(template.source, template.bindings)
    return dict(
        policy_version=PRESENTATION_POLICY_VERSION,
        dedicated_language_rows=[
            dict(label=row["label"], binding_id=row["binding_id"], languages=row["fixed_languages"])
            for row in rows
            if row["label"].casefold() in _LANGUAGE_LABELS
        ],
        fixed_core_rows=[
            dict(label=row["label"], languages=row["fixed_languages"])
            for row in rows
            if row["label"].casefold() in _CORE_LABELS and row["binding_id"] is None
        ],
        core_bindings=[
            row["binding_id"]
            for row in rows
            if row["label"].casefold() in _CORE_LABELS and row["binding_id"]
        ],
    )


def apply_language_wording(source, owner_instructions):
    """Apply explicit display-only replacements to standalone items in language rows."""
    instruction = " ".join(owner_instructions.split()).rstrip(".!")
    request = next(
        (match for pattern in _CPP_WORDING_REQUESTS if (match := pattern.fullmatch(instruction))),
        None,
    )
    if request is None:
        return source
    version = request["version"]
    item = re.compile(
        rf"(?<![^,;|•·])(\s*)C\+\+\s*{version}(?=\s*(?:[,;|•·]|\.?\s*$))",
        re.IGNORECASE,
    )
    for row in reversed(_rows(source)):
        if row["label"].casefold() in _LANGUAGE_LABELS:
            start, end = row["content_span"]
            replacement = item.sub(r"\g<1>C++", source[start:end])
            source = source[:start] + replacement + source[end:]
    return source


def _scope(content, template):
    context = presentation_context(template)
    blocks = {block.binding_id: block for block in content.blocks}
    occupied = set()
    for row in context["dedicated_language_rows"]:
        if row["binding_id"]:
            block = blocks.get(row["binding_id"])
            if block:
                for entry in block.entries:
                    occupied.update(_languages(entry.text))
        else:
            occupied.update(row["languages"])
    return occupied, set(context["core_bindings"])


def presentation_findings(content, template):
    occupied, core = _scope(content, template)
    findings = []
    for row in presentation_context(template)["fixed_core_rows"]:
        duplicates = sorted(occupied.intersection(row["languages"]))
        if duplicates:
            findings.append(
                dict(
                    binding_id=None,
                    fact_ids=[],
                    message="The fixed template Core/Development row repeats programming languages "
                    "from the dedicated language row: " + ", ".join(duplicates) + ". "
                    "Repair the trusted template category; generated content cannot change "
                    "this fixed row.",
                )
            )
    for block in content.blocks:
        if block.binding_id not in core:
            continue
        entries = [
            entry for entry in block.entries if occupied.intersection(_languages(entry.text))
        ]
        if entries:
            languages = sorted(
                {name for entry in entries for name in _languages(entry.text)} & occupied
            )
            findings.append(
                dict(
                    binding_id=block.binding_id,
                    fact_ids=list(
                        dict.fromkeys(ident for entry in entries for ident in entry.fact_ids)
                    )[:30],
                    message="Programming languages already occupy the dedicated language row; remove their "
                    "duplicate names from Core/Development while retaining supported nonlanguage "
                    "skills: " + ", ".join(languages),
                )
            )
    return findings


def _normalize_entry(entry, occupied):
    parts, cursor = [], 0
    for separator in _SEPARATORS.finditer(entry.text):
        parts.append((cursor, separator.start(), separator[0]))
        cursor = separator.end()
    parts.append((cursor, len(entry.text), ""))
    kept, removed = [], False
    for start, end, separator in parts:
        fragment = entry.text[start:end]
        candidate = fragment.strip()
        if end == len(entry.text):
            candidate = candidate.removesuffix(".")
        token = _LANGUAGE_TOKEN.fullmatch(candidate)
        if token and _canonical(token[0]) in occupied:
            removed = True
            continue
        if fragment.strip():
            left = start + len(fragment) - len(fragment.lstrip())
            kept.append((left, start + len(fragment.rstrip()), separator))
    if not removed:
        return entry.model_copy(deep=True)
    if not kept:
        return None
    text = "".join(
        entry.text[start:end] + (separator if i < len(kept) - 1 else "")
        for i, (start, end, separator) in enumerate(kept)
    )
    emphasis = []
    for original in entry.emphasis:
        if original in text:
            emphasis.append(original)
            continue
        start = entry.text.find(original)
        end = start + len(original)
        emphasis.extend(
            entry.text[max(start, left) : min(end, right)].strip()
            for left, right, _ in kept
            if max(start, left) < min(end, right)
        )
    valid, spans = [], []
    for fragment in dict.fromkeys(emphasis):
        start = text.find(fragment)
        end = start + len(fragment)
        if fragment and start >= 0 and not any(start < b and a < end for a, b in spans):
            valid.append(fragment)
            spans.append((start, end))
    return entry.model_copy(update=dict(text=text, emphasis=valid), deep=True)


_HEADLINE_FORBIDDEN = re.compile(r"[/,;:()\[\]{}|\\\n]")
_HEADLINE_QUALIFIER = re.compile(r"\([^()]*\)")


def accepted_headline(text, language):
    """A vacancy role short and clear enough for the CV header, else None (standard title).

    Owner rule: a qualifier in parentheses is dropped ("Senior C++ Developer (Fintech)"),
    but a comma rejects the title because it often reorders the words.
    """
    if not text:
        return None
    text = " ".join(_HEADLINE_QUALIFIER.sub(" ", text).split())
    if (
        len(text) > 40
        or len(text.split()) > 5
        or _HEADLINE_FORBIDDEN.search(text)
        or not re.search(r"[^\W\d_]", text)
        or (language == "en" and re.search(r"[А-Яа-яЁё]", text))
    ):
        return None
    return text


def normalize_presentation(content, template):
    """Call only after validating original entries, provenance and emphasis."""
    occupied, core = _scope(content, template)
    blocks = []
    for block in content.blocks:
        entries = [
            updated
            for entry in block.entries
            if (
                updated := _normalize_entry(entry, occupied)
                if block.binding_id in core
                else entry.model_copy(deep=True)
            )
            is not None
        ]
        # Owner rule: generated text is never bold; highlights read as noise in a CV.
        entries = [entry.model_copy(update={"emphasis": []}) for entry in entries]
        blocks.append(block.model_copy(update={"entries": entries}, deep=True))
    headline = accepted_headline(content.headline, template.metadata.language)
    return content.model_copy(update={"blocks": blocks, "headline": headline}, deep=True)
