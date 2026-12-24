"""Conservative labelled-template extraction. Absence and ambiguity stay unknown."""

from decimal import Decimal
import re
from urllib.parse import parse_qs, urlsplit

from job_watcher.contracts.live import CompensationRange, FactEvidence, FactsV2
from .identity import normalize_job_url

EXTRACTOR_VERSION = "templates-v6"
LABELS = {
    "role": ("role", "position", "vacancy", "роль", "позиция", "вакансия"),
    "company": ("company", "компания", "работодатель"),
    "company_website_url": ("company website", "company website url", "website", "сайт компании"),
    "company_careers_url": ("company careers", "company careers url", "careers", "карьера"),
    "hiring_locations": ("hiring locations", "hiring regions", "локации найма"),
    "skills": ("skills", "requirements", "technologies", "stack", "навыки", "требования", "стек"),
    "work_arrangement": ("work arrangement", "format", "формат"),
    "hiring_countries": ("hiring countries", "eligible countries", "страны найма"),
    "work_authorization": ("work authorization", "work authorization required", "право на работу"),
    "seniority": ("seniority", "level", "уровень"),
    "experience_years_min": ("experience", "required experience", "опыт"),
    "required_overlap_hours": ("required overlap hours", "timezone overlap", "пересечение часов"),
    "working_languages": ("working languages", "working language", "рабочий язык"),
    "employment_types": ("employment type", "employment types", "тип занятости"),
    "compensation": ("salary", "compensation", "зарплата"),
}
NEGATED = re.compile(r"\b(?:not|no longer)\b|не\s+(?:требует|нуж|удал|рассматр)", re.I)


def tokens(value):
    return [part.strip() for part in re.split("[,;/]", value) if part.strip()]


def normalized(value):
    if isinstance(value, list):
        return sorted(item.casefold() for item in value)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value.casefold() if isinstance(value, str) else value


def alias_value(field, value, aliases):
    table = aliases.get(field, {})
    for canonical, variants in table.items():
        if value.casefold() in {canonical.casefold(), *(item.casefold() for item in variants)}:
            return canonical
    if field == "skills" and re.fullmatch(r"c\+\+\s*\d{2}", value, re.I):
        return "C++"
    return value


def parse_salary(value):
    currencies = {
        code
        for pattern, code in [
            (r"\bUSD\b|\$", "USD"),
            (r"\bEUR\b|€", "EUR"),
            (r"\bRUB\b|₽|руб", "RUB"),
        ]
        if re.search(pattern, value, re.I)
    }
    periods = {
        period
        for pattern, period in [
            (r"/month|per month|monthly|месяц|/мес", "month"),
            (r"/year|per year|annually|в год", "year"),
            (r"/hour|per hour|hourly|в час", "hour"),
        ]
        if re.search(pattern, value, re.I)
    }
    number = r"(?:\d{1,3}(?:[ ,\u00a0]\d{3})+|\d+)(?:\.\d{1,2})?"
    bounds = re.search(r"(" + number + r")(k)?\s*(?:[-–]\s*(" + number + r")(k)?)?", value, re.I)
    if len(currencies) != 1 or len(periods) != 1 or bounds is None:
        return None
    prefix = re.sub(
        r"USD|EUR|RUB|руб|[$€₽]|from|up to|от|до", "", value[: bounds.start()], flags=re.I
    )
    if prefix.strip() or re.search(r"\d", value[bounds.end() :]):
        return None

    def amount(number, suffix):
        return Decimal(re.sub(r"[ ,\u00a0]", "", number)) * (1000 if suffix else 1)

    low = amount(bounds[1], bounds[2])
    high = amount(bounds[3], bounds[4]) if bounds[3] else low
    qualifier = re.sub(r"USD|EUR|RUB|руб|[$€₽]", "", value[: bounds.start()], flags=re.I).strip()
    if bounds[3] is None and re.fullmatch(r"up to|до", qualifier, re.I):
        low = None
    elif bounds[3] is None and re.fullmatch(r"from|от", qualifier, re.I):
        high = None
    gross = bool(re.search(r"gross|до налог", value, re.I))
    net = bool(re.search(r"\bnet\b|на руки", value, re.I))
    basis = ("gross" if gross else "net") if gross != net else None
    try:
        return CompensationRange(
            minimum=low,
            maximum=high,
            currency=next(iter(currencies)),
            period=next(iter(periods)),
            basis=basis,
        )
    except ValueError:
        return None


def parse_field(field, value, aliases):
    if field in {"company_website_url", "company_careers_url"}:
        from job_watcher.contracts.company import public_web_url

        return public_web_url(value)
    if field == "experience_years_min" and re.fullmatch(
        r"no experience(?: required)?|none|not required|без опыта(?: работы)?", value, re.I
    ):
        return Decimal("0")
    if NEGATED.search(value):
        return None
    if field in {"role", "company", "seniority"}:
        if field == "role":
            hits = [
                canonical
                for canonical, variants in aliases.get("role", {}).items()
                if any(
                    re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", value, re.I)
                    for term in [canonical] + variants
                )
            ]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                return None
        return alias_value(field, value, aliases)
    if field == "work_arrangement":
        mapping = {
            "remote": "remote",
            "удаленно": "remote",
            "удалённо": "remote",
            "hybrid": "hybrid",
            "гибрид": "hybrid",
            "on-site": "on_site",
            "onsite": "on_site",
            "on_site": "on_site",
            "офис": "on_site",
        }
        return mapping.get(value.casefold())
    if field in {"experience_years_min", "required_overlap_hours"}:
        units = (
            r"(?:years?|лет|года?|год)"
            if field == "experience_years_min"
            else r"(?:hours?|час(?:а|ов)?)"
        )
        match = re.fullmatch(
            r"(?:at least\s+|minimum\s+|от\s+)?(\d+(?:\.\d+)?)\s*\+?\s*" + units, value, re.I
        )
        # The overlap label already names hours, so a bare scalar is explicit.
        if match is None and field == "required_overlap_hours":
            match = re.fullmatch(r"(\d+(?:\.\d+)?)", value)
        return Decimal(match[1]) if match else None
    if field == "compensation":
        return parse_salary(value)
    if field in {
        "hiring_countries",
        "hiring_locations",
        "work_authorization",
        "working_languages",
        "employment_types",
        "skills",
    }:
        if value.casefold() in {"none", "no restrictions", "нет ограничений"}:
            return []
        if field == "hiring_countries" and value.casefold() in {
            "worldwide",
            "any country",
            "весь мир",
        }:
            return ["*"]
        if field == "hiring_countries" and any(
            part.upper() in {"EU", "EEA", "EMEA", "APAC", "CIS"} for part in tokens(value)
        ):
            return None
        return [alias_value(field, part, aliases) for part in tokens(value)]
    return None


def extract_facts(publication, aliases):
    observations = {}
    offset = 0
    for line in publication.text.splitlines(keepends=True):
        for field, labels in LABELS.items():
            match = re.match(
                r"\s*(?:" + "|".join(re.escape(label) for label in labels) + r")\s*:\s*(\S.*?)\s*$",
                line,
                re.I,
            )
            if match:
                value = parse_field(field, match[1], aliases)
                evidence = FactEvidence(
                    source_id=publication.source_id,
                    external_id=publication.external_id,
                    start=offset + match.start(1),
                    end=offset + match.end(1),
                )
                observations.setdefault(field, []).append((value, evidence))
        offset += len(line)
    # A configured title alias can be recognized in a headline, never unrelated prose.
    if "role" not in observations and publication.text.strip():
        headline = publication.text.splitlines()[0]
        if not NEGATED.search(headline):
            hits = []
            for canonical, variants in aliases.get("role", {}).items():
                if any(
                    re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", headline, re.I)
                    for term in [canonical] + variants
                ):
                    hits.append(canonical)
            if len(hits) == 1:
                observations["role"] = [
                    (
                        hits[0],
                        FactEvidence(
                            source_id=publication.source_id,
                            external_id=publication.external_id,
                            start=0,
                            end=len(headline),
                        ),
                    )
                ]
    values, evidence = {}, {}
    for field, items in observations.items():
        if field == "work_authorization":
            # Preserve explicit unresolved conditions for conditional eligibility.
            evidence[field] = [span for _, span in items]
        known = [value for value, _ in items]
        if (
            known
            and known[0] is not None
            and all(normalized(v) == normalized(known[0]) for v in known)
        ):
            values[field] = known[0]
            evidence[field] = [span for _, span in items]
    exclusions = []
    for term, variants in aliases.get("exclusions", {}).items():
        for line in publication.text.splitlines():
            if not NEGATED.search(line) and any(
                re.search(r"(?<!\w)" + re.escape(v) + r"(?!\w)", line, re.I)
                for v in [term] + variants
            ):
                exclusions.append(term)
                break
    return FactsV2(
        **values, exclusions=exclusions, evidence=evidence, extractor_version=EXTRACTOR_VERSION
    )


def select_application_url(candidates):
    matches = set()
    for value in candidates:
        if not value:
            continue
        try:
            normalized_url = normalize_job_url(value)
            parts = urlsplit(normalized_url)
            if parts.hostname == "hirify.me":
                from job_watcher.web_reader.hirify_normalization import hirify_job_id

                if hirify_job_id(normalized_url):
                    matches.add("https://hirify.me" + parts.path.rstrip("/"))
                continue
            if parts.hostname in {"t.me", "telegram.me"}:
                continue
            job_path = re.search(
                r"/(?:jobs?|vacancy|vacancies|careers?)/(?:view/)?([^/]+)/?$", parts.path, re.I
            )
            # A category or search slug is not a vacancy identifier. Restrict
            # generic templates to numeric IDs, UUIDs, or slugs ending in an ID.
            detail_id = bool(
                job_path
                and re.fullmatch(
                    r"(?:\d+|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[A-Za-z][A-Za-z0-9_-]*-\d+)",
                    job_path[1],
                    re.I,
                )
            )
            query = parse_qs(parts.query)
            job_query = any(query.get(key) for key in ("gh_jid", "jobid", "job_id", "vacancyid"))
            if detail_id or job_query:
                matches.add(normalized_url)
        except ValueError:
            continue
    return next(iter(matches)) if len(matches) == 1 else None
