"""Deterministic language variants of a registered master template (no model calls).

Only fixed, unbound text changes: the marked language preamble and phrases from the owner
phrasebook. Bindings, URLs, command names and comments are never rewritten, and the variant
keeps the master's binding and role IDs.
"""

from bisect import bisect_right
from hashlib import sha256
from io import BytesIO
import json
import re
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from job_watcher.contracts.base import WireModel
from .latex_intake import balanced_group, escape_latex, scan_latex

PREAMBLE_BEGIN = "% jm:language-preamble:begin"
PREAMBLE_END = "% jm:language-preamble:end"

# Preamble commands whose arguments are visible resume text (ModernCV header).
_PREAMBLE_TEXT = {"name", "firstname", "familyname", "title", "address", "extrainfo", "quote"}
# Body commands whose arguments are never visible prose: argument indexes, or None for all.
_NON_TEXT = {
    "href": (0,),
    "textcolor": (0,),
    "url": None,
    "email": None,
    "homepage": None,
    "social": None,
    "phone": None,
    "photo": None,
    "includegraphics": None,
    "color": None,
    "begin": None,
    "end": None,
    "hspace": None,
    "vspace": None,
    "setlength": None,
    "addtolength": None,
    "input": None,
    "include": None,
    "label": None,
    "ref": None,
    "cite": None,
    "fontsize": None,
    "definecolor": None,
    "newcommand": None,
    "renewcommand": None,
    "providecommand": None,
    "newenvironment": None,
    "renewenvironment": None,
    "setmainfont": None,
    "setsansfont": None,
    "setmonofont": None,
    "newfontfamily": None,
    "usepackage": None,
    "moderncvstyle": None,
    "moderncvcolor": None,
}
_LINE_BREAK_OPTION = re.compile(r"\\\\\*?\s*\[[^\]\n]*\]")
_MATH = re.compile(r"(?<!\\)\$[^$\n]*(?<!\\)\$")
_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|https?://[^\s{}]+")
_SCRIPT = {"ru": re.compile(r"[A-Za-z]+"), "en": re.compile(r"[А-Яа-яЁё]+")}


class LocalizationError(ValueError):
    def __init__(self, code, words=()):
        super().__init__(code)
        self.code = code
        self.words = tuple(words)


class DerivedFrom(WireModel):
    template_id: str
    version: int
    language: str
    source_sha256: str
    phrasebook_sha256: str
    # Owner-written reference text for the bound fragments, if any.
    bindings_sha256: str | None = None


def preamble_region(source):
    """Return the (start, end) of the text between the language preamble markers."""
    lines = [m for m in re.finditer(r"(?m)^[ \t]*(%[^\n]*?)[ \t]*$", source)]
    begins = [m for m in lines if m[1] == PREAMBLE_BEGIN]
    ends = [m for m in lines if m[1] == PREAMBLE_END]
    if not begins and not ends:
        return None
    document = source.find(r"\begin{document}")
    if (
        len(begins) != 1
        or len(ends) != 1
        or begins[0].end() >= ends[0].start()
        or (document >= 0 and ends[0].end() > document)
    ):
        raise LocalizationError("invalid_language_preamble_markers")
    return begins[0].end() + 1, ends[0].start()


def _protected(source, bindings):
    """A mask of characters that are not translatable fixed text."""
    size = len(source)
    mask = bytearray(size)

    def protect(start, end):
        mask[max(start, 0) : min(end, size)] = b"\x01" * max(0, min(end, size) - max(start, 0))

    document = source.find(r"\begin{document}")
    finish = source.find(r"\end{document}")
    body_start = 0 if document < 0 else document
    protect(finish if finish >= 0 else size, size)
    spans = scan_latex(source)
    if document >= 0:
        # Before the body only the arguments of known header text commands are prose.
        protect(0, body_start)
        for span in spans:
            if span.start < body_start and span.command in _PREAMBLE_TEXT:
                for start, end in span.arguments:
                    mask[start:end] = bytes(end - start)
    for comment in re.finditer(r"(?<!\\)%[^\n]*", source):
        protect(comment.start(), comment.end())
    region = preamble_region(source)
    if region:
        protect(*region)
    for span in spans:
        # Preamble commands stay protected unless nested inside header text arguments.
        if span.start < body_start and span.command not in _PREAMBLE_TEXT and mask[span.start]:
            continue
        first = span.arguments[0][0] - 1 if span.arguments else span.end
        protect(span.start, first)
        for index, (start, end) in enumerate(span.arguments):
            protect(start - 1, start)
            protect(end, end + 1)
            if index + 1 < len(span.arguments):
                protect(end, span.arguments[index + 1][0])
            rule = _NON_TEXT.get(span.command, ())
            if rule is None or index in rule:
                protect(start, end)
        # Optional arguments are never prose: chained ones after the command name
        # (\makebox[w][c]) and environment options (\begin{itemize}[leftmargin=...]).
        name_end = span.start + 1 + len(span.command)
        for cursor in (name_end, span.end) if span.command == "begin" else (name_end,):
            while True:
                while cursor < size and source[cursor] in " \t*":
                    cursor += 1
                if cursor >= size or source[cursor] != "[":
                    break
                try:
                    _, after = balanced_group(source, cursor, "[", "]")
                except ValueError:
                    break
                protect(cursor, after)
                cursor = after
    for pattern in (_LINE_BREAK_OPTION, _MATH, _ADDRESS):
        for match in pattern.finditer(source):
            protect(match.start(), match.end())
    for binding in bindings:
        protect(binding.start, binding.end)
    for match in re.finditer(r"\\[^A-Za-z]", source):
        # Escapes such as \# stay part of the text; a bare backslash pair is a line break.
        if match[0] == "\\\\":
            protect(match.start(), match.end())
    return mask


def _runs(mask, start, end):
    index = start
    while index < end:
        kind = mask[index]
        stop = index
        while stop < end and mask[stop] == kind:
            stop += 1
        yield index, stop, not kind
        index = stop


def _phrase_pattern(pairs):
    ordered = sorted(pairs, key=lambda item: -len(item[0]))
    if not ordered:
        return None, {}
    escaped = {escape_latex(src): escape_latex(dst) for src, dst in ordered}
    pattern = re.compile(
        r"(?<!\w)(?:" + "|".join(re.escape(escape_latex(src)) for src, _ in ordered) + r")(?!\w)"
    )
    return pattern, escaped


def translate_text(text, pattern, replacements):
    return pattern.sub(lambda match: replacements[match[0]], text) if pattern else text


def phrase_pairs(phrasebook, source_language, target_language, *, header=False):
    """Phrase replacements; kept terms map to themselves so no phrase rewrites inside them.

    In the header, header-scoped phrases replace a general phrase with the same text.
    """
    scopes = ("anywhere", "header") if header else ("anywhere",)
    pairs = [
        (p.text(source_language), p.text(target_language))
        for scope in scopes
        for p in phrasebook.phrases
        if p.scope == scope
    ]
    return pairs + [(term, term) for term in phrasebook.keep]


def header_region(source):
    """The visible header: from the document body to its first section."""
    document = source.find(r"\begin{document}")
    start = 0 if document < 0 else document
    section = next(
        (s.start for s in scan_latex(source) if s.command == "section" and s.start > start),
        len(source),
    )
    return start, section


def untranslated_words(texts, phrasebook, target_language):
    """Words in the wrong script that are neither kept terms nor target phrases."""
    allowed = [escape_latex(t) for t in phrasebook.keep] + [
        escape_latex(p.text(target_language)) for p in phrasebook.phrases
    ]
    allowed.sort(key=len, reverse=True)
    mask = (
        re.compile(r"(?<!\w)(?:" + "|".join(re.escape(t) for t in allowed) + r")(?!\w)")
        if allowed
        else None
    )
    found = []
    for text in texts:
        remaining = mask.sub(" ", text) if mask else text
        remaining = re.sub(r"\\[A-Za-z]+", " ", remaining)
        found += _SCRIPT[target_language].findall(remaining)
    return sorted(set(found))


class _OffsetMap:
    def __init__(self):
        self.pieces = []

    def add(self, old_start, old_end, new_start, new_end):
        self.pieces.append((old_start, old_end, new_start, new_end))

    def __call__(self, position):
        starts = [piece[0] for piece in self.pieces]
        index = bisect_right(starts, position) - 1
        if index < 0:
            raise LocalizationError("unmapped_template_position")
        old_start, old_end, new_start, new_end = self.pieces[index]
        if position == old_start:
            return new_start
        if old_end - old_start == new_end - new_start and position <= old_end:
            return new_start + position - old_start
        if position == old_end:
            return new_end
        raise LocalizationError("unmapped_template_position")


def localize_source(source, bindings, phrasebook, source_language, target_language):
    """Return (variant source, offset map, translated text runs)."""
    if source_language == target_language:
        raise LocalizationError("same_language_variant")
    if {source_language, target_language} - set(phrasebook.languages):
        raise LocalizationError("phrasebook_language_missing")
    region = preamble_region(source)
    if region is None:
        raise LocalizationError("missing_language_preamble_markers")
    mask = _protected(source, bindings)
    pattern, replacements = _phrase_pattern(
        phrase_pairs(phrasebook, source_language, target_language)
    )
    header_pattern, header_replacements = _phrase_pattern(
        phrase_pairs(phrasebook, source_language, target_language, header=True)
    )
    header_start, header_end = header_region(source)
    output, offsets, texts = [], _OffsetMap(), []
    preamble = phrasebook.languages[target_language].preamble.strip("\n") + "\n"
    length = 0

    def emit(old_start, old_end, text):
        nonlocal length
        output.append(text)
        offsets.add(old_start, old_end, length, length + len(text))
        length += len(text)

    def copy(start, end):
        for run_start, run_end, translatable in _runs(mask, start, end):
            piece = source[run_start:run_end]
            if translatable:
                if header_start <= run_start < header_end:
                    piece = translate_text(piece, header_pattern, header_replacements)
                else:
                    piece = translate_text(piece, pattern, replacements)
                texts.append(piece)
            emit(run_start, run_end, piece)

    copy(0, region[0])
    emit(region[0], region[1], preamble)
    copy(region[1], len(source))
    return "".join(output), offsets, texts


def localize_fragment(text, phrasebook, source_language, target_language):
    """Translate fixed phrases in a source fragment, leaving commands and URLs untouched."""
    mask = _protected(text, [])
    pattern, replacements = _phrase_pattern(
        phrase_pairs(phrasebook, source_language, target_language)
    )
    return "".join(
        translate_text(text[start:end], pattern, replacements) if translatable else text[start:end]
        for start, end, translatable in _runs(mask, 0, len(text))
    )


def _bound_text_error(kind, text):
    if not text.strip() or len(text) > 8192 or "\n\n" in text.strip():
        return True
    items = text.strip().startswith("\\item")
    return items != (kind == "items") or (kind != "items" and "\\item" in text)


def parse_binding_texts(raw: bytes):
    """Owner reference text per binding ID: {"bindings": {"summary": "..."}}."""
    try:
        data = json.loads(raw.decode("utf-8"))
        texts = data["bindings"]
        if set(data) != {"bindings"} or not isinstance(texts, dict):
            raise ValueError
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in texts.items()):
            raise ValueError
    except (UnicodeError, ValueError, KeyError, TypeError):
        raise LocalizationError("invalid_binding_texts") from None
    return texts, sha256(raw).hexdigest()


def replace_bound_text(source, bindings, entries, texts):
    """Put owner reference text into every binding and shift the dependent offsets."""
    if set(texts) != {binding.id for binding in bindings}:
        raise LocalizationError("binding_texts_must_cover_every_binding")
    ordered = sorted(bindings, key=lambda binding: binding.start)
    for binding in ordered:
        if _bound_text_error(binding.kind, texts[binding.id]):
            raise LocalizationError("invalid_binding_text", (binding.id,))

    def shift(position):
        return position + sum(
            len(texts[b.id]) - (b.end - b.start) for b in ordered if b.end <= position
        )

    replaced = []
    for binding in ordered:
        start = shift(binding.start)
        replaced.append(
            binding.model_copy(
                update={
                    "start": start,
                    "end": start + len(texts[binding.id]),
                    "original_text": texts[binding.id],
                }
            )
        )
    for binding in reversed(ordered):
        source = source[: binding.start] + texts[binding.id] + source[binding.end :]
    order = {binding.id: index for index, binding in enumerate(bindings)}
    replaced.sort(key=lambda binding: order[binding.id])
    moved = [
        entry.model_copy(update={"start": shift(entry.start), "end": shift(entry.end)})
        for entry in entries
    ]
    return source, replaced, moved


def derive_variant(master, phrasebook_snapshot, target_language, store, binding_texts=None):
    """Build a language variant snapshot of a registered master template.

    Without `binding_texts` the bound fragments keep the master's wording, so every binding
    becomes required. With owner-written text in the target language the variant is usable
    as is and keeps the master's required bindings.
    """
    from .templates import TemplateSnapshot

    phrasebook = phrasebook_snapshot.phrasebook
    source_language = master.metadata.language
    if master.derived_from is not None:
        raise LocalizationError("variant_requires_master_template")
    slot = master.headline
    variant, offsets, texts = localize_source(
        master.source,
        master.bindings + ([slot] if slot else []),
        phrasebook,
        source_language,
        target_language,
    )
    title = None
    if slot is not None:
        # The header slot is protected like a binding and translated on its own.
        pattern, replacements = _phrase_pattern(
            phrase_pairs(phrasebook, source_language, target_language, header=True)
        )
        title = translate_text(slot.original_text, pattern, replacements)
        texts.append(title)
    words = untranslated_words(texts, phrasebook, target_language)
    if words:
        raise LocalizationError("untranslated_fixed_text", words)
    bindings = [
        binding.model_copy(update={"start": offsets(binding.start), "end": offsets(binding.end)})
        for binding in master.bindings
    ]
    if any(variant[b.start : b.end] != b.original_text for b in bindings):
        raise LocalizationError("binding_moved")
    entries = [
        entry.model_copy(update={"start": offsets(entry.start), "end": offsets(entry.end)})
        for entry in master.experience_entries
    ]
    headline = None
    if slot is not None:
        start, end = offsets(slot.start), offsets(slot.end)
        if variant[start:end] != slot.original_text:
            raise LocalizationError("binding_moved")
        delta = len(title) - (end - start)
        variant = variant[:start] + title + variant[end:]
        headline = slot.model_copy(
            update={"start": start, "end": start + len(title), "original_text": title}
        )

        def moved(item):
            if item.start < end:
                return item
            return item.model_copy(update={"start": item.start + delta, "end": item.end + delta})

        bindings = [moved(binding) for binding in bindings]
        entries = [moved(entry) for entry in entries]
    texts_sha256 = None
    required = [binding.id for binding in bindings]
    if binding_texts is not None:
        texts, texts_sha256 = binding_texts
        variant, bindings, entries = replace_bound_text(variant, bindings, entries, texts)
        required = list(master.required_bindings)
    metadata = master.metadata.model_copy(
        update={
            "language": target_language,
            "compiler": phrasebook.languages[target_language].compiler,
        }
    )
    layout = variant
    for binding in reversed(bindings):
        layout = layout[: binding.start] + "<" + binding.id + ">" + layout[binding.end :]
    archive = BytesIO()
    with (
        ZipFile(
            store.open(
                master.metadata.owner_id, master.artifact.job_id, master.artifact.artifact_id
            )
        ) as source,
        ZipFile(archive, "w", ZIP_DEFLATED) as target,
    ):
        names = source.namelist()
        if metadata.entrypoint not in names or "registration.json" not in names:
            raise LocalizationError("master_artifact_incomplete")
        for name in names:
            if name == metadata.entrypoint:
                target.writestr(name, variant.encode())
            elif name == "registration.json":
                target.writestr(name, metadata.model_dump_json())
            else:
                target.writestr(name, source.read(name))
    artifact = store.put(
        metadata.owner_id,
        uuid4(),
        "template",
        archive.getvalue(),
        filename=f"{metadata.template_id}-{target_language}.zip",
    )
    return TemplateSnapshot(
        metadata=metadata,
        source=variant,
        source_sha256=sha256(variant.encode()).hexdigest(),
        layout_sha256=sha256(layout.encode()).hexdigest(),
        bindings=bindings,
        artifact=artifact,
        original_source_sha256=master.original_source_sha256,
        experience_entries=entries,
        required_bindings=required,
        headline=headline,
        derived_from=DerivedFrom(
            template_id=master.metadata.template_id,
            version=master.metadata.version,
            language=source_language,
            source_sha256=master.source_sha256,
            phrasebook_sha256=phrasebook_snapshot.sha256,
            bindings_sha256=texts_sha256,
        ),
    )
