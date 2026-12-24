"""Conservative original-vacancy links; no reveal requests or guessed domains."""

import re
from urllib.parse import urlsplit

from job_watcher.contracts.company import public_web_url
from .company_links import LinksHTML

SOURCE_LABEL = re.compile(
    r"^(?:original (?:vacancy|job|posting)|vacancy source|view original|"
    r"источник вакансии|оригинал вакансии|вакансия в источнике)$",
    re.I,
)


def extract_original_vacancy_url(data: dict) -> str | None:
    text = data.get("description") or ""
    if not isinstance(text, str) or len(text) > 150000:
        return None
    if data.get("description_format") == "html":
        parser = LinksHTML()
        parser.feed(text)
        links = parser.links
    else:
        links = [
            (url, label) for label, url in re.findall(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)", text)
        ]
        links += [
            (url, label)
            for label, url in re.findall(
                r"(?im)^\s*(original vacancy|original job|vacancy source|источник вакансии|оригинал вакансии)\s*:\s*(https?://\S+)\s*$",
                text,
            )
        ]
    candidates = {
        url
        for href, label in links
        if SOURCE_LABEL.fullmatch(" ".join(label.split()))
        and (url := public_web_url(href))
        and urlsplit(url).hostname not in {"hirify.me", "www.hirify.me"}
    }
    return next(iter(candidates)) if len(candidates) == 1 else None
