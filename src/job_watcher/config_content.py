"""Validated opt-in Telegram-first content and bounded retrieval settings."""

from pydantic import Field, model_validator

from .contracts.base import WireModel
from .contracts.rendering import RenderingSettings

# Transport-attempt knobs cannot change extracted content, so tuning them must
# not invalidate extraction caches or force discovery refreshes. Rendering only
# runs after a shell failure (never cached), so it is excluded as well.
_TRANSPORT_ONLY = frozenset(
    {"max_address_attempts", "max_total_attempts", "address_timeout_seconds", "rendering"}
)


class ContentSettings(WireModel):
    enabled: bool = False
    telegram_text: bool = True
    follow_links: bool = True
    fallback_to_post: bool = True
    structural_triage: bool = True
    fetch_timeout_seconds: int = Field(default=15, ge=1, le=60)
    total_timeout_seconds: int = Field(default=30, ge=2, le=120)
    max_response_bytes: int = Field(default=2097152, ge=1024, le=8388608)
    max_redirects: int = Field(default=3, ge=0, le=5)
    cache_ttl_seconds: int = Field(default=86400, ge=60, le=604800)
    discovery_cache_ttl_seconds: int = Field(default=900, ge=60, le=86400)
    host_interval_seconds: int = Field(default=2, ge=0, le=60)
    max_in_flight: int = Field(default=2, ge=1, le=8)
    discovery_page_size: int = Field(default=50, ge=1, le=200)
    # Sequential fallback among validated public addresses, inside the same
    # per-hop/total deadlines: never multiplies the retrieval budget. An address
    # cap above the hop timeout is harmless: the hop deadline always wins.
    max_address_attempts: int = Field(default=2, ge=1, le=4)
    max_total_attempts: int = Field(default=6, ge=1, le=12)
    address_timeout_seconds: int = Field(default=5, ge=1, le=60)
    # Optional sandboxed JavaScript rendering of explicit render_required shells.
    rendering: RenderingSettings = Field(default_factory=RenderingSettings)

    @model_validator(mode="after")
    def bounded_deadline(self):
        if self.fetch_timeout_seconds > self.total_timeout_seconds:
            raise ValueError("fetch timeout must fit the total retrieval deadline")
        if self.max_address_attempts > self.max_total_attempts:
            raise ValueError("per-hop address attempts must fit the total attempt budget")
        if self.rendering.enabled and not self.enabled:
            raise ValueError("rendering requires original retrieval")
        return self

    @property
    def extraction_fingerprint(self):
        from hashlib import sha256
        import json

        return (
            "linkedin-discovery-v2:"
            + sha256(
                json.dumps(
                    self.model_dump(mode="json", exclude=_TRANSPORT_ONLY), sort_keys=True
                ).encode()
            ).hexdigest()
        )
