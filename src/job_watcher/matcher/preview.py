"""Build display excerpts from the exact body assessed by the matcher."""

from hashlib import sha256

from job_watcher.contracts.preview import VacancyPreview
from job_watcher.domain.job_card import extract_job_card


def build_preview(text, content_key, *, content_origin=None, display=None):
    """Prefer validated model quotes for title/employer; fall back to the template card."""
    card = extract_job_card(text, trusted_hirify_header=content_origin == "hirify_api")
    version = "job-card-v1"
    for field in ("role", "company"):
        value = (display or {}).get(field)
        start = text.find(value) if isinstance(value, str) and value else -1
        if start >= 0:
            card[field] = {"value": value, "start": start, "end": start + len(value)}
            version = "job-card-v2"
    return VacancyPreview(
        content_key=content_key,
        content_sha256=sha256(text.encode()).hexdigest(),
        extractor_version=version,
        **card,
    )
