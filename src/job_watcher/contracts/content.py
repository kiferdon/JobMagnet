"""Versioned owner-allowlisted post content and bounded original retrieval."""

from datetime import datetime
from hashlib import sha256
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from .base import WireModel, utc_timestamp
from .company import public_web_url


class PublicationReference(WireModel):
    source_id: str = Field(min_length=1, max_length=200)
    external_id: str = Field(min_length=1, max_length=500)
    source_revision: int = Field(ge=1)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def of(cls, publication):
        return cls(**publication.model_dump(include=set(cls.model_fields)))


def validate_content_key(key, origin, source=None):
    if origin == "telegram_post" and key.startswith("telegram:"):
        if source is None or key != f"telegram:{source.source_id}:{source.external_id}":
            raise ValueError("post content key must match its source reference")
    elif public_web_url(key) is None:
        raise ValueError("content key must be a public URL or exact post reference")
    if origin == "original_page" and (urlsplit(key).hostname or "").casefold().removeprefix(
        "www."
    ) in {"t.me", "telegram.me", "telegram.dog"}:
        raise ValueError("Telegram messages are not original web-page content")
    if origin == "telegram_post" and source is None:
        raise ValueError("post content requires source provenance")
    return key


class VacancyContent(WireModel):
    origin: Literal["telegram_post", "original_page"]
    key: str = Field(min_length=1, max_length=2048)
    text: str = Field(min_length=1, max_length=150000, repr=False)
    fetched_at: datetime
    source: PublicationReference | None = None
    parent: PublicationReference | None = None
    source_url: str | None = None
    job_url: str | None = None
    quality: Literal["complete", "post_fallback", "fragment"] = "complete"
    adapter: str | None = Field(default=None, max_length=100)
    content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    notify: bool = False

    @field_validator("fetched_at")
    @classmethod
    def utc(cls, value):
        return utc_timestamp(value)

    @field_validator("source_url", "job_url")
    @classmethod
    def safe_link(cls, value):
        if value is not None and public_web_url(value) is None:
            raise ValueError("content links must be public HTTP(S)")
        return value

    @model_validator(mode="after")
    def exact_provenance(self):
        validate_content_key(self.key, self.origin, self.source)
        if not self.key.startswith("telegram:"):
            from job_watcher.domain.job_links import canonical_job_link

            normalized = canonical_job_link(self.key)
            if normalized is None:
                raise ValueError("content URL is not a vacancy/post identity")
            object.__setattr__(self, "key", normalized)
        if not self.text.strip():
            raise ValueError("description text is empty")
        if (
            self.origin == "original_page"
            and self.quality != "complete"
            and (self.quality != "fragment" or self.source is None or self.source_url != self.key)
        ):
            raise ValueError("web fragments require the exact source URL and publication reference")
        actual = sha256(self.text.encode()).hexdigest()
        if self.content_sha256 is not None and self.content_sha256 != actual:
            raise ValueError("content hash mismatch")
        object.__setattr__(self, "content_sha256", actual)
        return self

    @property
    def application_url(self):
        """Legacy storage-key interface, not a claim about an apply destination."""
        return self.key

    @property
    def original_url(self):
        return self.job_url


class DescriptionRequest(WireModel):
    request_id: UUID
    publication: PublicationReference
    target_url: str = Field(max_length=2048)
    parent: PublicationReference | None = None
    notify: bool = False
    force: bool = False

    @field_validator("target_url")
    @classmethod
    def public_target(cls, value):
        if public_web_url(value) is None:
            raise ValueError("retrieval target must be public HTTP(S)")
        return value


class DescriptionResult(WireModel):
    request_id: UUID
    publication: PublicationReference
    target_url: str = Field(max_length=2048)
    outcome: Literal["fetched", "cached", "failed", "listing"]
    content: VacancyContent | None = None
    links: list[str] = Field(default_factory=list, max_length=1000)
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,99}$")
    message: str | None = Field(default=None, max_length=500)
    http_status: int | None = Field(default=None, ge=100, le=599)
    retry_after: datetime | None = None
    redirects: list[str] = Field(default_factory=list, max_length=5)

    _public_target = field_validator("target_url")(DescriptionRequest.public_target.__func__)

    @field_validator("links", "redirects")
    @classmethod
    def public_links(cls, values):
        if any(public_web_url(v) is None for v in values):
            raise ValueError("retrieval links must be public HTTP(S)")
        return values

    @field_validator("retry_after")
    @classmethod
    def utc_retry(cls, value):
        return utc_timestamp(value) if value is not None else None

    @model_validator(mode="after")
    def consistent_outcome(self):
        if self.outcome in {"fetched", "cached"} and (self.content is None or self.error_code):
            raise ValueError("successful retrieval needs content and no error")
        if self.outcome == "failed" and (not self.error_code or self.content is not None):
            raise ValueError("failed retrieval needs an error and no content")
        if self.outcome == "listing" and (
            not self.links or self.content is not None or self.error_code
        ):
            raise ValueError("a job listing needs links, not a fabricated merged description")
        return self


class CustomDescriptionRequest(WireModel):
    request_id: UUID
    owner_id: str = Field(min_length=1, max_length=100)
    target_url: str = Field(max_length=2048)
    force: bool = False

    _public_target = field_validator("target_url")(DescriptionRequest.public_target.__func__)

    @property
    def publication(self):
        return None

    @property
    def parent(self):
        return None

    @property
    def notify(self):
        return False


class CustomDescriptionResult(DescriptionResult):
    publication: None = Field(default=None, exclude=True)
    owner_id: str = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def owner_content(self):
        if self.content and (
            self.content.origin != "original_page"
            or self.content.source is not None
            or self.content.parent is not None
            or self.content.notify
        ):
            raise ValueError("custom content must have original-page owner provenance")
        return self


class DescriptionRequestV2(DescriptionRequest):
    retrieval_generation: int = Field(ge=1)
    extraction_version: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_.:-]+$")


def _author_key(value):
    import re

    if value is not None and not (
        re.fullmatch(r"urn:li:(?:person|member|organization):[A-Za-z0-9_-]+", value)
        or re.fullmatch(r"https://www\.linkedin\.com/(?:in|company)/[A-Za-z0-9_%.-]+", value)
    ):
        raise ValueError("author identity must be a stable identifier or canonical profile")
    return value


class DiscoveredJobLink(WireModel):
    raw_href: str = Field(min_length=1, max_length=2048, repr=False)
    candidate_url: str = Field(min_length=1, max_length=2048)
    origin: Literal["post_body", "author_comment"]
    comment_id: str | None = Field(default=None, min_length=1, max_length=200)
    evidence_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    revision_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    author_key: str | None = Field(default=None, max_length=300)

    _safe = field_validator("raw_href", "candidate_url")(DescriptionRequest.public_target.__func__)
    _author = field_validator("author_key")(_author_key)

    @model_validator(mode="after")
    def attribution(self):
        from job_watcher.domain.job_links import canonical_job_link

        if canonical_job_link(self.candidate_url) != self.candidate_url:
            raise ValueError("candidate must have canonical identity")
        if self.origin == "author_comment" and (
            not self.author_key or not (self.comment_id or self.evidence_sha256)
        ):
            raise ValueError("comment needs author and scoped evidence identity")
        if self.origin == "post_body" and self.comment_id:
            raise ValueError("body evidence cannot identify a comment")
        return self


class LinkDiscoverySnapshot(WireModel):
    post_url: str = Field(max_length=2048)
    final_url: str = Field(max_length=2048)
    redirects: list[str] = Field(default_factory=list, max_length=5)
    post_key: str = Field(pattern=r"^urn:li:(activity|share):[1-9][0-9]*$")
    author_key: str | None = Field(default=None, max_length=300)
    observed_at: datetime
    document_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    scope: Literal["linkedin_public_post"] = "linkedin_public_post"
    complete: bool
    links: list[DiscoveredJobLink] = Field(default_factory=list, max_length=20)

    _safe = field_validator("post_url", "final_url")(DescriptionRequest.public_target.__func__)
    _redirects = field_validator("redirects")(DescriptionResult.public_links.__func__)
    _author = field_validator("author_key")(_author_key)
    _utc = field_validator("observed_at")(utc_timestamp)

    @model_validator(mode="after")
    def evidence(self):
        import json
        from job_watcher.web_reader.readable_pages import post_identifier
        from job_watcher.domain.job_links import canonical_job_link

        ident = post_identifier(self.final_url)
        if not ident or f"urn:li:{ident[0]}:{ident[1]}" != self.post_key:
            raise ValueError("final document must match its bound post")
        if canonical_job_link(self.post_url) != self.post_url:
            raise ValueError("post scope must be canonical")
        if any(
            x.origin == "author_comment" and x.author_key != self.author_key for x in self.links
        ):
            raise ValueError("comment author differs from primary author")
        values = sorted(
            json.dumps(x.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
            for x in self.links
        )
        actual = sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
        if self.evidence_sha256 is not None and self.evidence_sha256 != actual:
            raise ValueError("discovery evidence fingerprint mismatch")
        object.__setattr__(self, "evidence_sha256", actual)
        return self


class DescriptionResultV2(DescriptionResult):
    retrieval_generation: int = Field(ge=1)
    extraction_version: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_.:-]+$")
    outcome: Literal["fetched", "cached", "failed", "listing", "discovery"]
    discovery: LinkDiscoverySnapshot | None = None
    diagnostic_stage: (
        Literal["dns", "connect", "tls", "headers", "body", "extraction", "discovery"] | None
    ) = None
    # Safe count of socket attempts (address fallbacks included) for one fetch.
    diagnostic_attempts: int | None = Field(default=None, ge=0, le=64)

    @model_validator(mode="after")
    def discovery_outcome(self):
        from job_watcher.domain.job_links import canonical_job_link

        if self.outcome == "discovery" and (
            self.discovery is None or self.content is not None or self.error_code
        ):
            raise ValueError("discovery requires snapshot without description or error")
        if self.discovery:
            if self.discovery.post_url != canonical_job_link(self.target_url):
                raise ValueError("discovery scope differs from request")
            if self.discovery.final_url not in [self.target_url, *self.redirects]:
                raise ValueError("discovery lacks verified document provenance")
            if self.outcome not in {"discovery", "fetched", "cached"}:
                raise ValueError("snapshot needs successful observation")
            if self.links and set(self.links) != {x.candidate_url for x in self.discovery.links}:
                raise ValueError("discovery links conflict with evidence")
        return self
