"""Cheap structural routing; uncertainty is never a suitability rejection."""

from dataclasses import dataclass
import re
from typing import Literal

from .job_links import candidate_job_link, telegram_post_reference

ROLE = re.compile(
    r"C\+\+|unreal|unity|develop|engineer|разработ|программист|designer|дизайн|худож|artist|animator|producer|продюсер|tester|тестиров",
    re.I,
)
JOB = re.compile(r"ваканси|ищем|требуется|hiring|looking for|job opening|в команд", re.I)
REQUIREMENTS = re.compile(r"требован|requirements|experience|опыт|навык|skills|ожидаем", re.I)
TASKS = re.compile(r"обязанност|responsibilit|задачи|предстоит|you will|what you.ll", re.I)
TERMS = re.compile(r"услови|salary|зарплат|remote|удал[её]н|relocat|оплат|benefits", re.I)
CONTACT = re.compile(r"отклик|apply|contact|пишите|отправ|резюме|@[A-Za-z0-9_]{5,}", re.I)
HEADING = re.compile(r"(?im)^\s*(?:#{1,3}\s*)?(?:вакансия|job opening|position)\s*[:—–-]\s*\S")
ADMIN = re.compile(r"техническое объявление|scheduled maintenance|канал на обслуживании", re.I)
MULTIPLE = re.compile(
    r"в разные команды|несколько вакансий|дайджест|подборка вакансий|job digest|multiple (?:jobs|roles)|jobs roundup",
    re.I,
)

_HIRING_PREFIX = re.compile(
    r"^(?:(?:we(?:['’]re| are)\s+)?(?:hiring|looking for|seeking)\b|"
    r"(?:job opening|vacancy|position)\s*:|(?:ищем|требуется)\b)[\s:–—-]*"
    r"(?:(?:an?|the)\s+)?",
    re.I,
)
_ROLE_TITLE = re.compile(
    r"\b(?:swe|sde|sdet|qa|engineer|developer|programmer|designer|editor|manager|"
    r"producer|artist|animator|tester|analyst|interpreter|recruiter|specialist|"
    r"разработчик\w*|инженер\w*|дизайнер\w*|менеджер\w*)\b",
    re.I,
)
_TITLE_SEPARATOR = re.compile(
    r"[|•]|\s+[—–-]\s+|[.!?](?=\s|$)|\s+(?=with\b|who\b|from\b|to\b|wanted\b|\()",
    re.I,
)


def sparse_post_role(text: str) -> str | None:
    """Find one explicit role in the body of an already identified source post."""
    if MULTIPLE.search(text):
        return None
    roles = {}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in lines:
        line = re.sub(r"^[^\w]+", "", line)
        announcement = _HIRING_PREFIX.match(line)
        wanted = re.search(r"\s+wanted\b", line, re.I)
        if not announcement and not wanted and len(lines) != 1:
            continue
        title = _TITLE_SEPARATOR.split(line[announcement.end() :] if announcement else line, 1)[
            0
        ].strip(" :–—-!.,")
        role = list(_ROLE_TITLE.finditer(title))
        if (
            1 <= len(title.split()) <= 10
            and role
            and (announcement or wanted or role[-1].end() == len(title))
            and not re.search(r"[,/;]|\b(?:and|or|who|with|for|to|is|are)\b", title, re.I)
        ):
            roles[title.casefold()] = title
    return next(iter(roles.values())) if len(roles) == 1 else None


@dataclass(frozen=True)
class PostTriage:
    kind: Literal["single", "multiple", "linked", "other", "uncertain"]
    links: tuple[str, ...] = ()
    spans: tuple[tuple[int, int], ...] = ()
    informative: bool = False
    blocker_hints: tuple[str, ...] = ()
    rejected: bool = False
    shared_span: tuple[int, int] | None = None


def triage_post(text: str, urls: list[str]) -> PostTriage:
    from job_watcher.web_reader.hirify_normalization import hirify_job_id

    role, job = bool(ROLE.search(text)), bool(JOB.search(text))
    # A post whose only external link is a plausible page is a link to its job,
    # whatever words the title uses ("SDET", "#job"); several links still need cues.
    external = {
        link
        for url in urls
        if (link := candidate_job_link(url, job_context=True)) and not telegram_post_reference(link)
    }
    context = role or job or bool(MULTIPLE.search(text)) or len(external) == 1
    preferred = {}
    for url in urls:
        link = candidate_job_link(url, job_context=context)
        if link:
            ident = hirify_job_id(link)
            preferred.setdefault(("hirify", ident) if ident else ("url", link), link)
    links = tuple(sorted(set(preferred.values())))
    sections = sum(bool(p.search(text)) for p in [REQUIREMENTS, TASKS, TERMS, CONTACT])
    informative = bool((role or job) and sections >= 2 and len(text.strip()) >= 60)
    starts = [m.start() for m in HEADING.finditer(text)]
    spans = (
        tuple(
            (a, starts[i + 1] if i + 1 < len(starts) else len(text)) for i, a in enumerate(starts)
        )
        if len(starts) > 1
        else ()
    )
    if len(links) > 1 or spans:
        kind = "multiple"
    elif links:
        kind = "linked"
    elif MULTIPLE.search(text):
        kind = "uncertain"
    elif role or job or sparse_post_role(text):
        kind = "single"
    elif ADMIN.search(text) and not links:
        kind = "other"
    else:
        kind = "uncertain"
    shared = (0, starts[0]) if spans and starts[0] > 0 and text[: starts[0]].strip() else None
    return PostTriage(kind, links, spans, informative, shared_span=shared)
