"""Trusted ModernCV experience fragments, separated from model-generated wording."""

from hashlib import sha256
import re

from job_watcher.contracts.base import WireModel
from .latex_intake import scan_latex, plain_latex


class ExperienceEntry(WireModel):
    scope_id: str
    start: int
    end: int
    start_year: int
    end_year: int


_ROLE_MARKER = re.compile(r"%[ \t]*jm:role-id:[ \t]*(\S*)[ \t]*$")
_ROLE_ID = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,78}[a-z0-9])?$")


def legacy_role_scope(source, entry):
    """The pre-2026-11-26 hash of company and full date text; used only for rescoping."""
    company = plain_latex(source[slice(*entry.arguments[1])]).casefold()
    dates = plain_latex(source[slice(*entry.arguments[0])]).casefold()
    normalized = re.sub(r"[^a-zа-яё0-9]", "", company) + "|" + re.sub(r"[^a-zа-яё0-9]", "", dates)
    return "role:" + sha256(normalized.encode()).hexdigest()[:20]


def _marker(source, entry):
    """Return (marker start, explicit id) for a role-id comment directly before an entry."""
    before = source[: entry.start].rstrip()
    line_start = before.rfind("\n") + 1
    match = _ROLE_MARKER.match(before[line_start:].lstrip())
    if not match:
        return None, None
    if not _ROLE_ID.fullmatch(match[1]):
        raise ValueError("invalid jm:role-id marker")
    return line_start + len(before[line_start:]) - len(before[line_start:].lstrip()), match[1]


def company_text(source, entry):
    raw = source[slice(*entry.arguments[1])]
    raw = re.sub(r"\\(?:color|textcolor)\s*\{[^{}]*\}", " ", raw)
    return plain_latex(raw).strip().strip("()[] ").strip()


def role_scope(source, entry):
    """A language-neutral role ID: company slug and start year, or an explicit marker."""
    _, explicit = _marker(source, entry)
    if explicit:
        return "role:" + explicit
    company = company_text(source, entry)
    years = re.findall(r"(?:19|20)\d{2}", plain_latex(source[slice(*entry.arguments[0])]))
    if not years or not company or not company.isascii():
        raise ValueError("role requires an explicit jm:role-id marker")
    slug = re.sub(r"[^a-z0-9]+", "-", company.casefold()).strip("-")[:60].strip("-")
    if not slug:
        raise ValueError("role requires an explicit jm:role-id marker")
    return f"role:{slug}-{min(years)}"


def optional_role_scope(source, entry):
    try:
        return role_scope(source, entry)
    except ValueError:
        return None


def stored_scope(template, span):
    """The scope stored in a snapshot for an entry span, never recomputed from its text."""
    return next(
        (e.scope_id for e in template.experience_entries if e.start <= span.start < e.end),
        None,
    )


def experience_entry_spans(source):
    spans = scan_latex(source)
    sections = [s for s in spans if s.command == "section" and s.arguments]
    work = next(
        (
            s
            for s in sections
            if source[slice(*s.arguments[0])].casefold() in {"work experience", "опыт работы"}
        ),
        None,
    )
    if work is None:
        return []
    end = next((s.start for s in sections if s.start > work.start), len(source))
    entries = [
        s
        for s in spans
        if s.command == "customcventry" and len(s.arguments) == 6 and work.start < s.start < end
    ]
    starts = [_marker(source, entry)[0] for entry in entries]
    starts = [entry.start if start is None else start for entry, start in zip(entries, starts)]
    result = []
    for index, entry in enumerate(entries):
        dates = plain_latex(source[slice(*entry.arguments[0])])
        years = [int(y) for y in re.findall(r"(?:19|20)\d{2}", dates)]
        finish = (
            9999
            if re.search(r"present|current|настоя|н\.\s*в\.", dates, re.I)
            else max(years, default=0)
        )
        result.append(
            ExperienceEntry(
                scope_id=role_scope(source, entry),
                start=starts[index],
                end=starts[index + 1] if index + 1 < len(entries) else entry.arguments[-1][1] + 1,
                start_year=min(years, default=0),
                end_year=finish,
            )
        )
    if len({e.scope_id for e in result}) != len(result):
        raise ValueError("ambiguous employment periods require explicit template registration")
    return result


def merge_experience_sources(primary, others, language, phrasebook=None):
    entries = experience_entry_spans(primary)
    if not others or not entries:
        return primary, set()
    catalog = {
        entry.scope_id: (entry, primary[entry.start : entry.end], False) for entry in entries
    }
    ordered = sorted(others, key=lambda text: ("Опыт работы" in text) != (language == "ru"))
    for source in ordered:
        source_language = "ru" if "Опыт работы" in source else "en"
        foreign = source_language != language
        for entry in experience_entry_spans(source):
            fragment = source[entry.start : entry.end]
            if foreign and phrasebook is not None:
                from .localization import localize_fragment

                fragment = localize_fragment(fragment, phrasebook, source_language, language)
            catalog.setdefault(entry.scope_id, (entry, fragment, foreign))
    chosen = sorted(
        catalog.values(),
        key=lambda value: (-value[0].end_year, -value[0].start_year, value[0].scope_id),
    )
    merged = (
        primary[: entries[0].start]
        + "\n".join(value[1] for value in chosen)
        + primary[entries[-1].end :]
    )
    return merged, {entry.scope_id for entry, fragment, foreign in chosen if foreign}
