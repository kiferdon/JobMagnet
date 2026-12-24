"""Conservative exact identifiers, independent of vacancy titles."""

import json
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from job_watcher.contracts.publications import PublicationInput


def normalize_job_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("job URL must use HTTP(S)")
    if parts.username or parts.password:
        raise ValueError("job URL must not contain credentials")
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.startswith("utm_") and key not in {"trk", "trackingId"}
    ]
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(query), "")
    )


def canonical_key(publication: PublicationInput) -> str:
    if publication.ats_namespace and publication.employer_job_id:
        identity = ["ats", publication.ats_namespace, publication.employer_job_id]
    elif hasattr(publication, "candidate_urls"):
        from .extraction import select_application_url

        url = select_application_url(
            [publication.application_url]
            if publication.application_url
            else publication.candidate_urls
        )
        identity = (
            ["url", normalize_job_url(url)]
            if url
            else ["publication", publication.source_id, publication.external_id]
        )
    elif publication.source_url:
        identity = ["url", normalize_job_url(publication.source_url)]
    else:
        identity = ["publication", publication.source_id, publication.external_id]
    return json.dumps(identity, ensure_ascii=False, separators=(",", ":"))
