"""Strict, pure mappings for unauthenticated public job APIs.

Covers documented ATS job-board APIs (Greenhouse, Ashby, Lever) and the public
job-list endpoint that playrix.com's own career pages load (its job pages are
JavaScript shells without the description).
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from job_watcher.web_reader.job_pages import (
    JobPage,
    PageError,
    ParsedJob,
    _public_link,
    _same_page,
    plain_text,
)


PLAYRIX_JOB_LIST = "https://playrix.com/api/v1/index.php?action=job/getList&options%5Blang%5D=en"
# Description sections of a Playrix job item, in page order, with their headings.
PLAYRIX_SECTIONS = (
    ("previewText", None),
    ("roleAbout", "About the role"),
    ("responsibilities", "Responsibilities"),
    ("requirements", "Requirements"),
    ("preferred", "Preferred"),
    ("ourStack", "Our stack"),
    ("detailText", None),
    ("workFormat", "Work format"),
    ("weOffer", "We offer"),
)


def _descriptor(url: str) -> tuple[str, str, str, str] | None:
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.username
            or parts.password
            or parts.port not in {None, 443}
        ):
            return None
    except ValueError:
        return None
    host = parts.hostname
    match = re.fullmatch(r"/job/open/([A-Za-z0-9+._-]+)/([A-Za-z0-9_-]+)/?", parts.path)
    if host in {"playrix.com", "www.playrix.com"} and match:
        section, identifier = match.groups()
        return "playrix", section, identifier, PLAYRIX_JOB_LIST
    match = re.fullmatch(r"/([A-Za-z0-9_-]+)/jobs/(\d+)/?", parts.path)
    if (
        host in {"job-boards.greenhouse.io", "boards.greenhouse.io", "job-boards.eu.greenhouse.io"}
        and match
    ):
        board, identifier = match.groups()
        # Job Board GETs use the documented public API host for EU pages too.
        api = "boards-api.greenhouse.io"
        return "greenhouse", board, identifier, f"https://{api}/v1/boards/{board}/jobs/{identifier}"
    match = re.fullmatch(r"/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)/?", parts.path)
    if not match:
        return None
    board, identifier = match.groups()
    if host == "jobs.ashbyhq.com":
        return "ashby", board, identifier, f"https://api.ashbyhq.com/posting-api/job-board/{board}"
    if host in {"jobs.lever.co", "jobs.eu.lever.co"}:
        api = "api.eu.lever.co" if host == "jobs.eu.lever.co" else "api.lever.co"
        return (
            "lever",
            board,
            identifier,
            f"https://{api}/v0/postings/{board}/{identifier}?mode=json",
        )
    return None


def public_api_request(job_url: str) -> str | None:
    """Return a public GET endpoint only for a recognized, exact job URL shape."""
    descriptor = _descriptor(job_url)
    return descriptor[3] if descriptor else None


def _text(value) -> str | None:
    return plain_text(value) or None


def extract_public_api(job_url: str, payload) -> JobPage:
    """Parse already-fetched public JSON; never authenticate or perform I/O."""
    descriptor = _descriptor(job_url)
    if descriptor is None:
        raise PageError("unsupported_source")
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except (ValueError, UnicodeError):
            raise PageError("invalid_response") from None
    if not isinstance(payload, dict):
        raise PageError("invalid_response")
    if payload.get("error") or payload.get("errors"):
        error = str(payload.get("error") or payload.get("errors")).lower()
        if "forbidden" in error or "denied" in error:
            raise PageError("access_denied")
        raise PageError("invalid_response")
    source, _, identifier, _ = descriptor
    if source == "playrix":
        return _playrix(job_url, identifier, payload)
    item = payload
    if source == "ashby":
        jobs = payload.get("jobs")
        if not isinstance(jobs, list):
            raise PageError("invalid_response")
        selected = [
            job
            for job in jobs
            if isinstance(job, dict)
            and (
                str(job.get("id")) == identifier
                or (
                    job.get("id") is None
                    and (link := _public_link(job_url, job.get("jobUrl")))
                    and _same_page(job_url, link)
                )
            )
        ]
        if not selected:
            raise PageError("job_not_found")
        if len(selected) > 1:
            raise PageError("ambiguous_job")
        item = selected[0]
    elif str(item.get("id")) != identifier:
        raise PageError("job_not_found")
    if source == "greenhouse":
        text = plain_text(item.get("content"))
        title = _text(item.get("title"))
    elif source == "ashby":
        text = plain_text(item.get("descriptionHtml")) or plain_text(item.get("descriptionPlain"))
        title = _text(item.get("title"))
    else:
        sections = [plain_text(item.get("description")) or plain_text(item.get("descriptionPlain"))]
        lists = item.get("lists", [])
        if not isinstance(lists, list):
            raise PageError("invalid_response")
        for section in lists:
            if not isinstance(section, dict):
                raise PageError("invalid_response")
            sections.extend([plain_text(section.get("text")), plain_text(section.get("content"))])
        sections.append(
            plain_text(item.get("additional")) or plain_text(item.get("additionalPlain"))
        )
        text = "\n".join(section for section in sections if section)
        title = _text(item.get("text"))
    if not text:
        raise PageError("missing_description")
    application = _public_link(job_url, item.get("applyUrl"))
    return JobPage(
        (ParsedJob(job_url, text, title, application_url=application, source_kind=f"{source}_api"),)
    )


def _playrix(job_url: str, code: str, payload: dict) -> JobPage:
    """Select the job whose code matches the page URL from the public job list."""
    items = payload.get("items")
    if payload.get("success") is not True or not isinstance(items, list):
        raise PageError("invalid_response")
    selected = [
        item
        for item in items
        if isinstance(item, dict) and item.get("code") == code and item.get("isHidden") is not True
    ]
    if not selected:
        raise PageError("job_not_found")
    if len(selected) > 1:
        raise PageError("ambiguous_job")
    item = selected[0]
    sections = []
    for key, heading in PLAYRIX_SECTIONS:
        text = plain_text(item.get(key))
        if text:
            sections.append(f"{heading}:\n{text}" if heading else text)
    if not sections:
        raise PageError("missing_description")
    title = _text(item.get("titleMsg")) or _text(item.get("name"))
    return JobPage(
        (ParsedJob(job_url, "\n\n".join(sections), title, "Playrix", source_kind="playrix_api"),)
    )
