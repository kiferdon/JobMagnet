"""Register immutable layout plus explicit editable content bindings."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from typing import Literal
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from pydantic import Field, model_validator

from job_watcher.contracts.applications import ArtifactMetadata, drop_legacy_template_fields
from job_watcher.contracts.base import WireModel
from .artifacts import ArtifactStore
from .latex_intake import scan_latex, escape_latex, plain_latex, balanced_group
from .localization import DerivedFrom, preamble_region
from .experience_layout import (
    _ROLE_ID,
    ExperienceEntry,
    legacy_role_scope,
    optional_role_scope,
    experience_entry_spans,
    merge_experience_sources,
)


class TemplateRegistration(WireModel):
    template_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    version: int = Field(ge=1)
    owner_id: str = "unbound"
    language: Literal["en", "ru"]
    entrypoint: str = "main.tex"
    compiler: Literal["pdflatex", "xelatex", "lualatex"] = "pdflatex"
    max_pages: int = Field(default=2, ge=1, le=10)

    _legacy_fields = model_validator(mode="before")(drop_legacy_template_fields)


class TextBinding(WireModel):
    id: str
    kind: Literal["paragraph", "items"]
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    original_text: str = Field(repr=False)
    scope_id: str | None = None


class TemplateSnapshot(WireModel):
    metadata: TemplateRegistration
    source: str = Field(repr=False)
    source_sha256: str
    layout_sha256: str
    bindings: list[TextBinding] = Field(repr=False)
    artifact: ArtifactMetadata
    baseline_pdf: ArtifactMetadata | None = None
    baseline_pages: int | None = Field(default=None, ge=1, le=10)
    compiler_image_id: str | None = None
    baseline_overflows_pt: list[float] = Field(default_factory=list)
    original_source_sha256: str | None = None
    experience_entries: list[ExperienceEntry] = Field(default_factory=list)
    required_bindings: list[str] = Field(default_factory=list)
    derived_from: DerivedFrom | None = None
    # Header role line: the default title, replaced by an accepted vacancy role.
    headline: TextBinding | None = None


_HEADLINE_MARKER = re.compile(r"(?m)^[ \t]*%[ \t]*jm:headline[ \t]*$")


def headline_slot(source):
    """The `\\textbf{...}` text after a `% jm:headline` line in the header, if marked."""
    markers = list(_HEADLINE_MARKER.finditer(source))
    if not markers:
        return None
    spans = scan_latex(source)
    section = next((s.start for s in spans if s.command == "section"), len(source))
    target = next(
        (s for s in spans if s.command == "textbf" and s.arguments and s.start > markers[0].end()),
        None,
    )
    if len(markers) > 1 or target is None or target.start > section:
        raise ValueError("invalid jm:headline marker")
    start, end = target.arguments[0]
    text = source[start:end]
    if not text.strip() or re.search(r"[\\{}%]", text):
        raise ValueError("invalid jm:headline marker")
    return TextBinding(id="headline", kind="paragraph", start=start, end=end, original_text=text)


def resume_title(source):
    """`First Last Headline` from a rendered ModernCV header, for the CV's file name.

    The headline is the `\\textbf{...}` after the `% jm:headline` marker, or else the first
    one in the header (between `\\begin{document}` and the first section). Returns None
    without a `\\name{First}{Last}`.
    """
    try:
        spans = scan_latex(source)
    except ValueError:
        return None
    name = next((s for s in spans if s.command == "name" and len(s.arguments) >= 2), None)
    if name is None:
        return None
    words = [_file_words(source[slice(*span)]) for span in name.arguments[:2]]
    if not all(words):
        return None
    begin = next(
        (
            s.end
            for s in spans
            if s.command == "begin" and s.arguments and source[slice(*s.arguments[0])] == "document"
        ),
        None,
    )
    marker = _HEADLINE_MARKER.search(source)
    after = marker.end() if marker else begin
    section = next((s.start for s in spans if s.command == "section"), len(source))
    title = next(
        (
            s
            for s in spans
            if s.command == "textbf"
            and s.arguments
            and after is not None
            and after < s.start < section
        ),
        None,
    )
    if title is not None:
        words.append(_file_words(source[slice(*title.arguments[0])]))
    stem = " ".join(word for word in words if word)[:96].strip(" .")
    return stem or None


def _file_words(latex):
    text = re.sub(r"[^\w +#&.,()-]", " ", plain_latex(latex))
    return " ".join(text.split())


_PROJECT_MARKER = re.compile(r"(?m)^[ \t]*%[ \t]*jm:project-id:[ \t]*([^\n]*?)[ \t]*$")


def _bindings(source):
    spans = scan_latex(source)
    document = next(
        (
            s
            for s in spans
            if s.command == "begin"
            and s.arguments
            and source[s.arguments[0][0] : s.arguments[0][1]] == "document"
        ),
        None,
    )
    if document is None:
        raise ValueError("template has no document body")
    sections = [
        s for s in spans if s.command == "section" and s.start >= document.end and s.arguments
    ]
    bindings, stack, counters = [], [], {}
    document_end = next(
        (
            s.start
            for s in spans
            if s.command == "end" and s.arguments and source[slice(*s.arguments[0])] == "document"
        ),
        len(source),
    )
    for number, section in enumerate(sections):
        title = source[slice(*section.arguments[0])].casefold()
        section_end = sections[number + 1].start if number + 1 < len(sections) else document_end
        if title in {"summary", "профессиональное резюме"}:
            start, end = section.arguments[0][1] + 1, section_end
            while start < end and source[start].isspace():
                start += 1
            while end > start and source[end - 1].isspace():
                end -= 1
            if start < end and source[start] == "{":
                (start, end), _ = balanced_group(source, start)
            # Keep trusted surrounding paragraph/layout commands; only plain
            # summary text is automatically bound. Other layouts need registration.
            segment = source[start:end]
            if segment and "\\" not in segment:
                bindings.append(
                    TextBinding(
                        id="summary", kind="paragraph", start=start, end=end, original_text=segment
                    )
                )
        if title in {"skills", "навыки"}:
            cursor = section.arguments[0][1] + 1
            while cursor < section_end:
                if source[cursor] != "{":
                    cursor += 1
                    continue
                (start, end), cursor = balanced_group(source, cursor)
                fragment = source[start:end]
                bold = [s for s in scan_latex(fragment) if s.command == "textbf" and s.arguments]
                if len(bold) != 1:
                    continue
                content_start = start + bold[0].arguments[0][1] + 1
                while content_start < end and source[content_start] in " :\t\n":
                    content_start += 1
                while end > content_start and source[end - 1].isspace():
                    end -= 1
                if content_start < end and "\\" not in source[content_start:end]:
                    counters["skills"] = counters.get("skills", 0) + 1
                    bindings.append(
                        TextBinding(
                            id=f"skills-{counters['skills']}",
                            kind="paragraph",
                            start=content_start,
                            end=end,
                            original_text=source[content_start:end],
                        )
                    )
    for span in spans:
        if span.start < document.end or span.command not in {"begin", "end"} or not span.arguments:
            continue
        env = source[slice(*span.arguments[0])]
        if env != "itemize":
            continue
        if span.command == "begin":
            stack.append(span)
        elif stack:
            begin = stack.pop()
            items = [s for s in spans if s.command == "item" and begin.end <= s.start < span.start]
            if not items:
                continue
            heading = next(
                (
                    source[slice(*s.arguments[0])].casefold()
                    for s in reversed(sections)
                    if s.start < begin.start
                ),
                "experience",
            )
            group = "skills" if heading in {"skills", "навыки"} else "experience"
            counters[group] = counters.get(group, 0) + 1
            start, end = items[0].start, span.start
            bindings.append(
                TextBinding(
                    id=f"{group}-{counters[group]}",
                    kind="items",
                    start=start,
                    end=end,
                    original_text=source[start:end],
                )
            )
    if stack:
        raise ValueError("unclosed template list")
    bindings.sort(key=lambda b: b.start)
    if not bindings or any(a.end > b.start for a, b in zip(bindings, bindings[1:])):
        raise ValueError("missing or overlapping template text bindings")
    entries = [s for s in spans if s.command == "customcventry" and len(s.arguments) == 6]
    scoped = []
    for binding in bindings:
        entry = next(
            (
                entry
                for entry in entries
                if entry.arguments[-1][0] <= binding.start < entry.arguments[-1][1]
            ),
            None,
        )
        # Work roles must derive a stable ID (checked by experience_entry_spans);
        # other entries, such as education, keep a deterministic fallback.
        scope = entry and (optional_role_scope(source, entry) or legacy_role_scope(source, entry))
        scoped.append(binding.model_copy(update={"scope_id": scope}) if entry else binding)
    # A list outside any role, such as a selected project, names its inventory scope with a
    # `% jm:project-id: <id>` line before it; its facts use `Scope: project:<id>`.
    for marker in _PROJECT_MARKER.finditer(source):
        index = next((i for i, b in enumerate(scoped) if b.start > marker.end()), None)
        if (
            not _ROLE_ID.fullmatch(marker[1])
            or index is None
            or not scoped[index].id.startswith("experience-")
            or scoped[index].scope_id is not None
        ):
            raise ValueError("invalid jm:project-id marker")
        scoped[index] = scoped[index].model_copy(update={"scope_id": f"project:{marker[1]}"})
    return scoped


def register_template(
    bundle: Path,
    metadata: TemplateRegistration,
    store: ArtifactStore,
    *,
    related_sources=None,
    phrasebook=None,
):
    if bundle.is_symlink() or not bundle.is_dir():
        raise ValueError("template bundle must be a regular directory")
    entry = Path(metadata.entrypoint)
    if entry.is_absolute() or ".." in entry.parts or entry.suffix != ".tex":
        raise ValueError("invalid template entrypoint")
    files = sorted(bundle.rglob("*"))
    if any(p.is_symlink() for p in files):
        raise ValueError("template bundle must not contain symlinks")
    files = [p for p in files if p.is_file()]
    if len(files) > 100 or sum(p.stat().st_size for p in files) > store.max_bytes:
        raise ValueError("template bundle exceeds limits")
    try:
        source = (bundle / entry).read_text()
    except (OSError, UnicodeError):
        raise ValueError("template entrypoint unavailable") from None
    original_hash = sha256(source.encode()).hexdigest()
    preamble_region(source)  # markers are optional, but must be well formed when present
    source, required_scopes = merge_experience_sources(
        source, related_sources or [], metadata.language, phrasebook
    )
    bindings = _bindings(source)
    layout = source
    for binding in reversed(bindings):
        layout = layout[: binding.start] + "<" + binding.id + ">" + layout[binding.end :]
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for path in files:
            archive.writestr(
                path.relative_to(bundle).as_posix(),
                source.encode() if path == bundle / entry else path.read_bytes(),
            )
        archive.writestr("registration.json", metadata.model_dump_json())
    artifact = store.put(
        metadata.owner_id,
        uuid4(),
        "template",
        output.getvalue(),
        filename=metadata.template_id + ".zip",
    )
    return TemplateSnapshot(
        metadata=metadata,
        source=source,
        source_sha256=sha256(source.encode()).hexdigest(),
        layout_sha256=sha256(layout.encode()).hexdigest(),
        bindings=bindings,
        artifact=artifact,
        original_source_sha256=original_hash,
        experience_entries=experience_entry_spans(source),
        required_bindings=[
            binding.id for binding in bindings if binding.scope_id in required_scopes
        ],
        headline=headline_slot(source),
    )


def _skills_rows(source):
    """Outer spans of the `{\\textbf{Label:} ...}` rows in the skills section."""
    spans = scan_latex(source)
    sections = [s for s in spans if s.command == "section" and s.arguments]
    document_end = next(
        (
            s.start
            for s in spans
            if s.command == "end" and s.arguments and source[slice(*s.arguments[0])] == "document"
        ),
        len(source),
    )
    rows = []
    for number, section in enumerate(sections):
        if source[slice(*section.arguments[0])].casefold() not in {"skills", "навыки"}:
            continue
        cursor = section.arguments[0][1] + 1
        end = sections[number + 1].start if number + 1 < len(sections) else document_end
        while cursor < end:
            if source[cursor] != "{":
                cursor += 1
                continue
            start = cursor
            (inner_start, inner_end), cursor = balanced_group(source, cursor)
            fragment = source[inner_start:inner_end]
            if len([s for s in scan_latex(fragment) if s.command == "textbf"]) == 1:
                rows.append((start, cursor))
    return rows


def _empty_row_edits(source, rows, removed):
    """Remove emptied rows with their separators; trailing punctuation stays."""
    kept = [i for i in range(len(rows)) if i not in removed]
    if not kept:
        return []
    last = kept[-1]
    edits = [(rows[i][0], rows[i + 1][0], "") for i in sorted(removed) if i < last]
    if any(i > last for i in removed):
        edits.append((rows[last][1], rows[-1][1], ""))
    return edits


def render_template(
    template: TemplateSnapshot,
    content: dict[str, list[str]],
    *,
    excluded_roles=None,
    headline: str | None = None,
    owner_instructions: str = "",
) -> str:
    from .presentation import apply_language_wording
    from .tailoring import TextEntry, render_entry

    def render_value(value):
        return escape_latex(value) if isinstance(value, str) else render_entry(value)

    allowed = {binding.id for binding in template.bindings}
    if content.keys() - allowed:
        raise ValueError("unknown template content binding")
    excluded = set(excluded_roles or [])
    if excluded - {entry.scope_id for entry in template.experience_entries}:
        raise ValueError("unknown experience entry")
    edits = [
        (entry.start, entry.end, "")
        for entry in template.experience_entries
        if entry.scope_id in excluded
    ]
    itemize_ranges, stack = {}, []
    for span in scan_latex(template.source):
        if (
            span.command not in {"begin", "end"}
            or not span.arguments
            or template.source[slice(*span.arguments[0])] != "itemize"
        ):
            continue
        if span.command == "begin":
            stack.append(span.start)
        elif stack:
            itemize_ranges[span.start] = (stack.pop(), span.arguments[0][1] + 1)
    rows = _skills_rows(template.source)
    emptied = set()
    for binding in template.bindings:
        if binding.scope_id in excluded:
            continue
        if binding.id not in content:
            continue
        values = content[binding.id]
        if (
            not isinstance(values, list)
            or len(values) > 30
            or any(
                not isinstance(value, (str, TextEntry))
                or (isinstance(value, str) and len(value) > 5000)
                for value in values
            )
        ):
            raise ValueError("invalid template text content")
        if binding.kind == "paragraph":
            replacement = " ".join(render_value(value) for value in values)
            # A skills row followed by fixed ";" or "," would otherwise print ".;".
            if template.source[binding.end :].lstrip("} \t")[:1] in {";", ","}:
                replacement = replacement.rstrip().removesuffix(".")
            row = next(
                (i for i, (a, b) in enumerate(rows) if a < binding.start and binding.end < b), None
            )
            if row is not None and not replacement.strip():
                # A skills row the writer emptied loses its label too, not just its items.
                emptied.add(row)
                continue
        else:
            if not values:
                # An empty itemize is invalid LaTeX. Remove its environment,
                # preserving the surrounding role arguments and fixed layout.
                start, end = itemize_ranges[binding.end]
                edits.append((start, end, ""))
                continue
            replacement = "".join(r"\item " + render_value(value) + "\n" for value in values)
        edits.append((binding.start, binding.end, replacement))
    if headline and template.headline is not None:
        edits.append((template.headline.start, template.headline.end, escape_latex(headline)))
    edits += _empty_row_edits(template.source, rows, emptied)
    edits.sort(reverse=True)
    result = template.source
    for start, end, replacement in edits:
        result = result[:start] + replacement + result[end:]
    return apply_language_wording(result, owner_instructions)


def template_facts(template: TemplateSnapshot):
    from .experience import CandidateFact

    entries = [
        s
        for s in scan_latex(template.source)
        if s.command == "customcventry" and len(s.arguments) == 6
    ]
    facts = []
    for binding in template.bindings:
        text = plain_latex(binding.original_text)
        context = next(
            (
                " / ".join(plain_latex(template.source[slice(*a)]) for a in entry.arguments[:4])
                for entry in entries
                if entry.arguments[-1][0] <= binding.start < entry.arguments[-1][1]
            ),
            "",
        )
        if context:
            text = context + "\n" + text
        if text:
            facts.append(
                CandidateFact(
                    fact_id=template.metadata.template_id + "-" + binding.id,
                    status="needs_confirmation",
                    kind="skill" if binding.id.startswith("skills") else "experience",
                    language=template.metadata.language,
                    sources=["resume:" + template.metadata.template_id + "#" + binding.id],
                    scope_id=binding.scope_id,
                    text=text,
                )
            )
    return facts


def snapshot_path(directory: Path, template_id: str, version: int, language: str) -> Path:
    """Snapshot file for one language variant; pre-variant files used `<version>.json`."""
    current = directory / template_id / f"{version}.{language}.json"
    legacy = directory / template_id / f"{version}.json"
    return legacy if not current.exists() and legacy.exists() else current


def read_snapshot(path: Path) -> TemplateSnapshot:
    if path.is_symlink() or path.parent.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("private template unavailable")
    if path.stat().st_size > 2097152:
        raise ValueError("template snapshot exceeds limit")
    return TemplateSnapshot.model_validate_json(path.read_bytes())


def load_master(directory: Path, template_id: str, version: int) -> TemplateSnapshot:
    candidates = [
        read_snapshot(path)
        for path in sorted(
            {snapshot_path(directory, template_id, version, lang) for lang in ("en", "ru")}
        )
        if path.exists()
    ]
    masters = [
        t
        for t in candidates
        if t.derived_from is None
        and (t.metadata.template_id, t.metadata.version) == (template_id, version)
    ]
    if len(masters) != 1:
        raise ValueError("exactly one master template version is required")
    return masters[0]


def write_snapshot(directory: Path, snapshot: TemplateSnapshot, *, replace_variant=False) -> Path:
    from .artifacts import private_directory, private_write
    import os

    meta = snapshot.metadata
    folder = private_directory(directory / meta.template_id)
    path = folder / f"{meta.version}.{meta.language}.json"
    legacy = folder / f"{meta.version}.json"
    if legacy.exists() and read_snapshot(legacy).metadata.language == meta.language:
        raise ValueError("template version already registered")
    if path.exists() and not (
        replace_variant
        and snapshot.derived_from is not None
        and read_snapshot(path).derived_from is not None
    ):
        raise ValueError("template version already registered")
    temporary = folder / f".{path.name}.{uuid4().hex}.tmp"
    private_write(temporary, snapshot.model_dump_json().encode())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path
