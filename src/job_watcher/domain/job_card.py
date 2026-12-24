"""Conservative display metadata, with character offsets into unmodified input.

This projection is not a source of matching facts or hiring eligibility. Unknown
and multi-job text deliberately produce sparse cards rather than inferred facts.
"""

import re


_ROLE_LABEL = re.compile(r"(?:role|job title|position|должность|вакансия)\s*:\s*", re.I)
_COMPANY_LABEL = re.compile(r"(?:company|employer|компания|работодатель)\s*:\s*", re.I)
_COMPANY_INTRO = re.compile(r"welcome to\s+", re.I)
_COMPENSATION_LABEL = re.compile(r"(?:salary|compensation|зарплата|заработная плата)\s*:\s*", re.I)
_WORK_LABEL = re.compile(
    r"(?:work[ -]?arrangement|work format|формат(?: работы)?|место работы|location)\s*:\s*",
    re.I,
)
_ROLE_WORD = re.compile(
    r"\b(?:engineer|developer|programmer|architect|(?:technical|tech|team)\s+lead|"
    r"designer|artist|animator|analyst|tester|scientist|researcher|manager|producer|"
    r"разработчик|разработчица|программист|инженер|архитектор|дизайнер|художник|"
    r"аниматор|аналитик|тестировщик|менеджер|продюсер)\b",
    re.I,
)
_PROSE_START = re.compile(
    r"(?:we|our|you|your|the|experience|requirements|looking|work|collaborate|help|build|"
    r"develop|join|communicate|мы|вы|опыт|требования|работа)\b",
    re.I,
)
_SECTION = re.compile(
    r"(?:about(?: us| the company)?|requirements|responsibilities|benefits|description|"
    r"experience|skills|qualifications|schedule|location|salary|contacts|apply|"
    r"team|technologies|tasks|what|job description|company|"
    r"опыт(?: работы)?|график|условия|требования|обязанности|описание(?: работы)?|"
    r"о компании|контакты|зарплата|задачи|технологии|команда|стек|навыки|"
    r"образование|компания|формат(?: работы)?)\b",
    re.I,
)
_ANONYMOUS = re.compile(
    r"(?:anonymous|confidential|undisclosed|unknown|not (?:specified|disclosed)|"
    r"не (?:указан[ао]?|раскры[тт]а?)|аноним|скрыт|конфиденциальн)",
    re.I,
)
_WORK_WORD = re.compile(
    r"\b(?P<remote>remote|remotely|удал[её]нно|удал[её]нная(?: работа)?|удал[её]нка)\b|"
    r"\b(?P<hybrid>hybrid|гибрид(?:ный)?)\b|"
    r"\b(?P<on_site>on[ -]?site|in[ -]office|офис(?:ный)?|в офисе)\b",
    re.I,
)
_NEGATED = re.compile(r"\b(?:не|нет|без|not|no|without)\b", re.I)
_WORK_STATEMENT = re.compile(
    r"this is a (?:fully )?(?:remote|hybrid|on[ -]?site) (?:position|role|job)\b", re.I
)
_MAX_PREVIEW_TEXT_LENGTH = 300


def _bounded_text(item):
    """Omit a quote that cannot fit the wire contract; never truncate evidence."""
    return item if item and 1 <= len(item["value"]) <= _MAX_PREVIEW_TEXT_LENGTH else None


def _evidence(text: str, start: int, end: int) -> dict:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return {"value": text[start:end], "start": start, "end": end}


def _headline(value: str) -> bool:
    return bool(
        len(value) <= 120
        and len(value.split()) <= 12
        and _ROLE_WORD.search(value)
        and not _PROSE_START.match(value)
        and not re.search(r"\b(?:mentoring|experience with|years? of|опыт работы)\b", value, re.I)
        and not re.search(r"[.!?:;]|https?://", value)
    )


def _company(value: str, *, explicit: bool = False) -> bool:
    if not value or len(value) > 100 or _ANONYMOUS.search(value) or _SECTION.match(value):
        return False
    if _PROSE_START.match(value) or _ROLE_WORD.search(value) or _WORK_WORD.fullmatch(value):
        return False
    if not re.fullmatch(r"[\w &.,'’()\-]+", value):
        return False
    words = value.split()
    return len(words) <= 6 and (
        explicit or all(word[0].isupper() or word in {"&", "of", "and", "the"} for word in words)
    )


def extract_job_card(text: str, *, trusted_hirify_header: bool = False) -> dict:
    """Return display text and explicit work option spans; no I/O or inference.

    Spans use Python character indices (not bytes). Work option values are
    normalized; their spans retain the exact spelling of the supporting token.
    Only callers with verified Hirify API provenance may trust its normalized
    metadata header over identity and compensation quotes in the description.
    """
    empty = {"role": None, "company": None, "compensation": None, "work_arrangements": []}
    header_end = text.find("\n\nHirify description:\n")
    trusted_header = trusted_hirify_header and text.startswith("Role: ") and header_end >= 0
    lines = []
    offset = 0
    for original in text.splitlines(keepends=True):
        # Ignore decoration only at the line boundary, retaining source offsets.
        prefix = re.match(r"[^\w#]*", original).end()
        item = _evidence(text, offset + prefix, offset + len(original))
        offset += len(original)
        if item["value"] and not all(word.startswith("#") for word in item["value"].split()):
            lines.append(item)

    roles = []
    companies = []
    compensation = []
    work = []
    for index, line in enumerate(lines):
        value = line["value"]
        start = line["start"]
        role_label = _ROLE_LABEL.match(value)
        company_label = _COMPANY_LABEL.match(value)
        company_intro = _COMPANY_INTRO.match(value)
        compensation_label = _COMPENSATION_LABEL.match(value)
        work_label = _WORK_LABEL.match(value)
        role_start = start + role_label.end() if role_label else start
        role_text = text[role_start : line["end"]]
        inline = re.search(r"\s+(?:в|at)\s+", role_text, re.I)
        role_end = role_start + inline.start() if inline else line["end"]
        role = _evidence(text, role_start, role_end)
        identity_line = not trusted_header or start < header_end
        if identity_line and role["value"] and (role_label or _headline(role["value"])):
            adjacent = []
            if inline:
                candidate = _evidence(text, role_start + inline.end(), line["end"])
                # "Artist в поиске проектов" is prose; an inline employer is a name.
                if not candidate["value"][:1].islower() and _company(
                    candidate["value"], explicit=True
                ):
                    adjacent.append(candidate)
            elif index + 1 < len(lines):
                candidate = lines[index + 1]
                if not _COMPANY_INTRO.match(candidate["value"]) and _company(candidate["value"]):
                    adjacent.append(candidate)
            if not inline and index > 0:
                candidate = lines[index - 1]
                if _company(candidate["value"]):
                    adjacent.append(candidate)
            # After the first title, an unlabelled title-like line is another job
            # only when it is laid out like one (with an adjacent employer line).
            # Otherwise it is body prose mentioning the role, not a competing card.
            if role_label or not roles or adjacent:
                roles.append(role)
                companies.extend(adjacent)
        if company_label and identity_line:
            candidate = _evidence(text, start + company_label.end(), line["end"])
            if _company(candidate["value"], explicit=True):
                companies.append(candidate)
        if company_intro and identity_line and index > 0 and _headline(lines[index - 1]["value"]):
            candidate = _evidence(text, start + company_intro.end(), line["end"])
            if _company(candidate["value"]):
                companies.append(candidate)
        if compensation_label and (not trusted_header or start < header_end):
            candidate = _evidence(text, start + compensation_label.end(), line["end"])
            if candidate["value"]:
                compensation.append(candidate)

        work_text = value[work_label.end() :] if work_label else value
        matches = list(_WORK_WORD.finditer(work_text))
        statement = _WORK_STATEMENT.match(work_text) if not work_label else None
        if statement:
            # Only the assignment to this position is evidence, not unrelated
            # work words in later clauses (for example, hybrid systems).
            matches = [match for match in matches if match.end() <= statement.end()]
        # A plain option or location marker is explicit; prose mentioning the
        # same words is not. Labels may introduce a list of offered options.
        is_option = bool(matches and matches[0].start() == 0)
        tail = work_text[matches[0].end() :].strip() if is_option else ""
        is_option = is_option and (not tail or tail.startswith("("))
        if (work_label or is_option or statement) and not _NEGATED.search(work_text):
            work_start = start + (work_label.end() if work_label else 0)
            for match in matches:
                if match.lastgroup not in {item["value"] for item in work}:
                    work.append(
                        {
                            "value": match.lastgroup,
                            "start": work_start + match.start(),
                            "end": work_start + match.end(),
                        }
                    )

    # A source can repeat its title in the normalized header and original body.
    # Distinct role or employer text still identifies an ambiguous card.
    role_values = {item["value"] for item in roles}
    company_values = {item["value"].casefold() for item in companies}
    if len(role_values) > 1 or len(company_values) > 1:
        return empty
    return {
        "role": _bounded_text(roles[0] if roles else None),
        "company": _bounded_text(companies[0] if len(company_values) == 1 else None),
        "compensation": _bounded_text(
            compensation[0] if len({item["value"] for item in compensation}) == 1 else None
        ),
        "work_arrangements": work,
    }
