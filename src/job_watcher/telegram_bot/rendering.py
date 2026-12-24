"""Legacy local text and escaped HTML cards for individual live vacancies."""

from decimal import Decimal
from html import escape

from job_watcher.contracts.company import public_web_url


COUNTRY_NAMES = {
    "RU": "Russia",
    "DE": "Germany",
    "FR": "France",
    "GB": "United Kingdom",
    "UK": "United Kingdom",
    "US": "United States",
    "USA": "United States",
    "CA": "Canada",
    "NL": "Netherlands",
    "ES": "Spain",
    "PT": "Portugal",
    "PL": "Poland",
    "IT": "Italy",
    "CZ": "Czechia",
    "CH": "Switzerland",
    "AT": "Austria",
    "FI": "Finland",
    "SE": "Sweden",
    "NO": "Norway",
    "DK": "Denmark",
    "IE": "Ireland",
    "EE": "Estonia",
    "LV": "Latvia",
    "LT": "Lithuania",
    "GE": "Georgia",
    "AM": "Armenia",
    "KZ": "Kazakhstan",
    "RS": "Serbia",
    "TR": "Turkey",
    "AE": "United Arab Emirates",
    "SG": "Singapore",
    "AU": "Australia",
    "IN": "India",
    "IL": "Israel",
    "CY": "Cyprus",
}


def location_header(facts, work_arrangements=None):
    labels = {"remote": "Remote", "hybrid": "Hybrid", "on_site": "On-site"}
    arrangement = (
        " / ".join(
            labels[value]
            for value in dict.fromkeys(work_arrangements or [facts.work_arrangement])
            if value in labels
        )
        or "Work arrangement not specified"
    )
    countries = facts.hiring_countries or []
    if "*" in countries:
        area = "Worldwide"
    else:
        locations = [COUNTRY_NAMES.get(country.upper(), country) for country in countries]
        locations.extend(getattr(facts, "hiring_locations", None) or [])
        area = ", ".join(dict.fromkeys(locations)) or "Hiring location not specified"
    return arrangement + " · " + area


def _preview_field(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def _display_metadata(evaluation):
    preview = getattr(evaluation, "preview", None)
    role = _preview_field(_preview_field(preview, "role"), "value") or evaluation.facts.role
    company = (
        _preview_field(_preview_field(preview, "company"), "value") or evaluation.facts.company
    )
    work = [
        _preview_field(option, "value")
        for option in (_preview_field(preview, "work_arrangements", []) or [])
    ]
    compensation = _preview_field(_preview_field(preview, "compensation"), "value")
    return role, company, work, compensation


def render_notification(evaluation):
    facts = evaluation.facts
    role, company, work_arrangements, compensation = _display_metadata(evaluation)
    strong = [result for result in evaluation.profile_results if result.category == "strong"]
    lines = [
        ": ".join(value for value in (company, role or "Untitled vacancy") if value),
        evaluation.application_url or "Application link unknown",
        "Strong profiles: " + (", ".join(result.profile_name for result in strong) or "none"),
    ]
    if work_arrangements:
        lines.append(location_header(facts, work_arrangements))
    if compensation:
        lines.append("Stated compensation: " + compensation)
    for field, value in facts.model_dump(mode="json").items():
        if value is not None:
            lines.append(f"{field}: {value}")
    for result in evaluation.profile_results:
        lines.append(f"{result.profile_name} ({result.category})")
        if result.satisfied:
            lines.append("Satisfied: " + "; ".join(result.satisfied))
        if result.violated:
            lines.append("Violated: " + "; ".join(result.violated))
        if result.unknown:
            lines.append("Unknown: " + "; ".join(result.unknown))
        if result.preference_observations:
            lines.append("Preferences: " + "; ".join(result.preference_observations))
    unknown = [field for field, value in facts.model_dump().items() if value is None]
    if unknown:
        lines.append("Unknown conditions: " + ", ".join(unknown))
    return "\n".join(lines)


def split_notification(body, max_utf16_units=4000):
    """Keep links atomic and split other text only between Unicode code points."""
    import re

    if type(max_utf16_units) is not int or not 1 <= max_utf16_units <= 4000:
        raise ValueError("invalid Telegram part limit")
    parts, current, size = [], [], 0
    for token in re.findall(r"https?://\S+|.", body, re.S):
        width = len(token.encode("utf-16-le")) // 2
        if width > max_utf16_units:
            raise ValueError("an application link cannot fit the configured part limit")
        if size + width > max_utf16_units:
            parts.append("".join(current))
            current = []
            size = 0
        current.append(token)
        size += width
    if current:
        parts.append("".join(current))
    return parts


def render_live_notification(evaluation, timezone, thresholds=None, weights=None):
    from zoneinfo import ZoneInfo
    from job_watcher.domain.routing import best_result, result_data

    facts = evaluation.facts
    role, company_name, work_arrangements, compensation = _display_metadata(evaluation)
    company = escape(company_name or "")
    company_url = public_web_url(getattr(facts, "company_careers_url", None)) or public_web_url(
        getattr(facts, "company_website_url", None)
    )
    if company_url and facts.company and company_name == facts.company:
        company = f'<a href="{escape(company_url, quote=True)}">{company}</a>'
    # An employer the source does not name is omitted rather than labelled unknown.
    lines = [
        f"<b>{escape(role or 'Untitled vacancy')}</b>",
        *([f"<b>{company}</b>"] if company else []),
        "📍 <b>" + escape(location_header(facts, work_arrangements)) + "</b>",
    ]
    details = [facts.seniority.capitalize() if facts.seniority else None]
    details.extend(value.replace("_", " ").capitalize() for value in (facts.employment_types or []))
    details.extend(facts.working_languages or [])
    if any(details):
        lines.extend(["", escape(" · ".join(value for value in details if value))])
    if compensation:
        lines.extend(["", "💰 <b>Stated compensation</b>", escape(compensation)])
    if facts.skills:
        lines.extend(["", "🛠 <b>Skills</b>", escape(" · ".join(facts.skills[:10]))])
    best = best_result(evaluation.profile_results, thresholds=thresholds, weights=weights)
    if best is None and evaluation.profile_results and weights is None:
        rank = {"strong": 0, "potential": 1, "rejected": 2}
        best = min(
            (result_data(result) for result in evaluation.profile_results),
            key=lambda result: (rank.get(result.get("category"), 3), result["profile_id"]),
        )
    if best:
        lines.extend(["", "🎯 <b>Match</b>"])
        match = escape(best["profile_name"])
        if best.get("score") is not None:
            match += f" · <b>{Decimal(str(best['score'])):.2f}</b>"
            if best.get("weight") is not None:
                match += f" ({Decimal(str(best['raw_score'])):.2f} × weight {best['weight']})"
        lines.append(match)
        if best.get("coverage") is not None:
            coverage = round(Decimal(str(best["coverage"])) * 100)
            lines.append(f"Criteria resolved: <b>{coverage}%</b>")
        if best.get("feedback_applied"):
            lines.extend(
                [
                    "",
                    "💬 <b>Your feedback</b>",
                    escape(best.get("explanation") or "Your saved feedback affected this score."),
                ]
            )
    url = public_web_url(evaluation.application_url) or next(
        (link for link in evaluation.publication_urls if public_web_url(link)), None
    )
    if url:
        lines.extend(["", f'🔗 <a href="{escape(url, quote=True)}">View vacancy</a>'])
    zone = ZoneInfo(timezone)
    lines.append("")
    if evaluation.published_at:
        lines.append(
            "<i>Published: "
            + evaluation.published_at.astimezone(zone).strftime("%d %b, %H:%M:%S")
            + "</i>"
        )
    lines.append(
        "<i>Detected: "
        + evaluation.discovered_at.astimezone(zone).strftime("%d %b, %H:%M:%S")
        + " · "
        + escape(timezone)
        + "</i>"
    )
    return "\n".join(lines)
