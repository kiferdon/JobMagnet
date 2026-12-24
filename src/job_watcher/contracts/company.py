"""Optional public company links shared by source extraction and rendering."""

from ipaddress import ip_address
from urllib.parse import urlsplit

from pydantic import Field, field_validator

from .base import WireModel


def public_web_url(value):
    """Validate a link without resolving DNS or guessing a company's domain."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(c.isspace() or ord(c) < 32 or c in '<>"\\' for c in value):
        return None
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").casefold().rstrip(".")
        if (
            parts.scheme not in {"http", "https"}
            or not host
            or "." not in host
            or parts.username
            or parts.password
            or parts.port not in (None, 80, 443)
            or host.endswith((".localhost", ".local", ".internal"))
        ):
            return None
        try:
            if not ip_address(host).is_global:
                return None
        except ValueError:
            pass
    except ValueError:
        return None
    return value


class CompanyLinks(WireModel):
    website_url: str | None = Field(default=None, max_length=2048)
    careers_url: str | None = Field(default=None, max_length=2048)

    @field_validator("website_url", "careers_url")
    @classmethod
    def valid_link(cls, value):
        if value is not None and public_web_url(value) is None:
            raise ValueError("company link must be a public HTTP(S) URL without credentials")
        return value
