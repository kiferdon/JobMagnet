"""Conservative source metadata and the complete Hirify description, with no model calls."""

from html.parser import HTMLParser
import re
from urllib.parse import urlsplit


def hirify_job_id(url):
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.hostname != "hirify.me"
            or parts.port not in (None, 443)
            or parts.username
            or parts.password
        ):
            return None
        match = re.fullmatch(r"/jobs/([1-9]\d*)(?:-[A-Za-z0-9_-]+)?/?", parts.path)
        return int(match[1]) if match else None
    except (ValueError, TypeError):
        return None


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        elif tag in {"p", "div", "br", "li", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        elif tag in {"p", "div", "li", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_description(text, format):
    if not isinstance(text, str) or not text.strip() or len(text) > 150000:
        raise ValueError("missing or oversized Hirify description")
    if format == "html":
        parser = PlainHTML()
        parser.feed(text)
        text = "".join(parser.parts)
    return text.strip()


def scalar(value):
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
        raise ValueError("invalid Hirify metadata")
    return value.strip()


def location_names(values):
    """Read API names/code objects and legacy strings without inferring eligibility."""
    if not isinstance(values, list):
        return []
    names = []
    for value in values:
        if isinstance(value, dict):
            value = next(
                (
                    value[key]
                    for key in ("name_en", "name", "code")
                    if isinstance(value.get(key), str) and value[key].strip()
                ),
                None,
            )
        if not isinstance(value, str) or not value.strip():
            return []
        name = scalar(value)
        if re.fullmatch(r"[a-z]+(?:[_-][a-z]+)*", name):
            name = re.sub(r"[_-]", " ", name).title()
        names.append(name)
    return names


def salary_text(value):
    """Project the observed API salary range, never its derived USD statistics.

    Unsupported shapes stay absent rather than dropping an unknown pay basis.
    Market benchmark periods in salary_stats do not describe the vacancy's pay.
    """
    if (
        not isinstance(value, dict)
        or not {"min", "max"}.issubset(value)
        or set(value) - {"min", "max", "currency", "salary_in_usd"}
    ):
        return None
    lower, upper = value["min"], value["max"]
    if any(
        bound is not None and (type(bound) is not int or bound <= 0) for bound in (lower, upper)
    ):
        return None
    if lower is None and upper is None:
        return None
    if lower is not None and upper is not None and lower > upper:
        return None
    currency = value.get("currency")
    if currency not in (None, "") and (
        not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency)
    ):
        return None
    if lower is None:
        amount = f"up to {upper}"
    elif upper is None:
        amount = f"from {lower}"
    elif lower == upper:
        amount = str(lower)
    else:
        amount = f"{lower}–{upper}"
    return amount + (" " + currency if currency else "")


def normalize_vacancy(data):
    vacancy_id = data.get("vacancy_id")
    url = data.get("url")
    if type(vacancy_id) is not int or hirify_job_id(url) != vacancy_id:
        raise ValueError("Hirify vacancy identity mismatch")
    url = "https://hirify.me" + urlsplit(url).path.rstrip("/")
    lines = ["Role: " + scalar(data.get("title"))]
    protected_link_labels = []
    if data.get("company") and data.get("company_masked") is False:
        lines.append("Company: " + scalar(data["company"]))
        from .company_links import source_company_links

        links = source_company_links(data)
        for label, value in [
            ("Company website", links.website_url),
            ("Company careers", links.careers_url),
        ]:
            if value:
                lines.append(label + ": " + value)
                protected_link_labels.extend(
                    [r"company website(?: url)?", "website", "сайт компании"]
                    if label == "Company website"
                    else [r"company careers(?: url)?", "careers", "карьера"]
                )
    locations = location_names(data.get("regions")) + location_names(data.get("cities"))
    if locations:
        lines.append("Hiring locations: " + ", ".join(dict.fromkeys(locations)))
    for label, field in [("Skills", "skills"), ("Seniority", "grades")]:
        values = data.get(field)
        if isinstance(values, list) and values and (field != "grades" or len(values) == 1):
            lines.append(label + ": " + ", ".join(scalar(v) for v in values))
    formats = data.get("work_format")
    if (
        isinstance(formats, list)
        and len(formats) == 1
        and formats[0] in {"remote", "hybrid", "onsite"}
    ):
        lines.append("Work arrangement: " + formats[0])
    employment = data.get("employee_type")
    if isinstance(employment, list) and employment:
        mapping = {"employment": "employee", "b2b_contract": "contractor"}
        if all(value in mapping for value in employment):
            lines.append("Employment type: " + ", ".join(mapping[v] for v in employment))
    english = data.get("english_level")
    if isinstance(english, str) and re.fullmatch(r"[abc][12]", english, re.I):
        lines.append("Working languages: English " + english.upper())
    salary = salary_text(data.get("salary"))
    if salary:
        lines.append("Salary: " + salary)
    description = plain_description(data.get("description"), data.get("description_format"))
    if protected_link_labels:
        # Retain original description links as quoted source text. Resolved
        # structured/directory links in the header are authoritative for facts.
        description = re.sub(
            r"(?im)^([ \t]*(?:" + "|".join(protected_link_labels) + r")[ \t]*:)",
            r"> \1",
            description,
        )
    return url, "\n".join(lines) + "\n\nHirify description:\n" + description
