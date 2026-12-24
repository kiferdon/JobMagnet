"""Versioned interfaces of the optional local renderer boundary.

They are internal to the web-reader service (worker, render gateway, renderer
driver) but validated like wire models. Budgets may only be at or below the
values proven by the feasibility lab; raising one needs a new feasibility run.
"""

from datetime import date, datetime, timedelta
from hashlib import sha256
import ipaddress
from pathlib import Path
import re
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from .base import WireModel, utc_timestamp

PROVEN_BUDGETS = {
    "render_seconds": 15,
    "total_seconds": 30,
    "max_requests": 50,
    "max_bytes": 8388608,
    "max_response_bytes": 2097152,
    "max_dom_bytes": 2097152,
    "max_redirects": 3,
}
# A driver result is the DOM as one JSON string plus a few small fields; the
# gateway refuses larger result bodies from their headers, before reading them.
RESULT_OVERHEAD_BYTES = 262144
RENDER_STATUSES = (
    "rendered",
    "render_incomplete",
    "render_failed",
    "dom_too_large",
    "renderer_timeout",
    "renderer_crashed",
    "renderer_cancelled",
    "renderer_unavailable",
    "render_busy",
)
_HOSTNAME = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
)
# A sanitized host as the gateway names it: hostname or address literal, never a URL.
_SAFE_HOST = re.compile(r"[a-z0-9.:-]{1,253}")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_HEX64 = r"^[0-9a-f]{64}$"


def _public_url(value):
    from job_watcher.web_reader.safe_http import FetchError, _url

    if len(value) > 2048:
        raise ValueError("render URL is too long")
    try:
        _url(value)
    except FetchError:
        raise ValueError("render URL must be a public standard-port HTTP(S) URL") from None
    return value


class RenderBudgets(WireModel):
    render_seconds: int = Field(default=15, ge=1, le=15)
    total_seconds: int = Field(default=30, ge=2, le=30)
    max_requests: int = Field(default=50, ge=1, le=50)
    max_bytes: int = Field(default=8388608, ge=1024, le=8388608)
    max_response_bytes: int = Field(default=2097152, ge=1024, le=2097152)
    max_dom_bytes: int = Field(default=2097152, ge=1024, le=2097152)
    max_redirects: int = Field(default=3, ge=0, le=3)

    @model_validator(mode="after")
    def nested(self):
        if self.render_seconds >= self.total_seconds:
            raise ValueError("render time must fit inside the session deadline")
        if self.max_response_bytes > self.max_bytes:
            raise ValueError("one response cannot exceed the session byte budget")
        return self


class RequestBudgets(RenderBudgets):
    per_host_concurrency: Literal[1] = 1
    global_outbound: Literal[2] = 2


class RenderingSettings(WireModel):
    enabled: bool = False
    gateway_url: str | None = Field(default="http://render-gateway:8790", max_length=200)
    secret_file: Path | None = Field(default=Path("/run/secrets/render_control"), repr=False)
    allowed_hosts: list[str] = Field(default_factory=list, max_length=100)
    budgets: RenderBudgets = Field(default_factory=RenderBudgets)
    max_attempts: int = Field(default=2, ge=1, le=3)

    @field_validator("gateway_url")
    @classmethod
    def control_url(cls, value):
        if value is None:
            return value
        parts = urlsplit(value)
        try:
            port = parts.port
        except ValueError:
            raise ValueError("invalid render gateway URL") from None
        if (
            parts.scheme != "http"
            or not parts.hostname
            or not _HOSTNAME.fullmatch(parts.hostname)
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or parts.path not in {"", "/"}
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ValueError("render gateway must be a plain internal http://host:port URL")
        return value.rstrip("/")

    @field_validator("allowed_hosts")
    @classmethod
    def hostnames(cls, values):
        for value in values:
            try:
                ipaddress.ip_address(value)
            except ValueError:
                pass
            else:
                raise ValueError("render allowlist takes hostnames, not addresses")
            if len(value) > 253 or not _HOSTNAME.fullmatch(value) or "." not in value:
                raise ValueError("render allowlist entries must be lowercase hostnames")
        if len(set(values)) != len(values):
            raise ValueError("duplicate render allowlist host")
        return values

    @model_validator(mode="after")
    def activation(self):
        if self.enabled and (self.gateway_url is None or self.secret_file is None):
            raise ValueError("rendering requires a gateway URL and a control secret file")
        return self

    def host_allowed(self, host):
        return not self.allowed_hosts or host in self.allowed_hosts


class RenderRequestV1(WireModel):
    schema_version: Literal[1] = 1
    request_id: UUID
    url: str
    deadline_at: datetime
    budgets: RequestBudgets

    @field_validator("url")
    @classmethod
    def public(cls, value):
        return _public_url(value)

    @field_validator("deadline_at")
    @classmethod
    def utc(cls, value):
        return utc_timestamp(value)


class RenderCounters(WireModel):
    requests: int = Field(ge=0, le=10000)
    wire_bytes: int = Field(ge=0)
    decoded_bytes: int = Field(ge=0)
    denied: int = Field(ge=0, le=10000)
    outbound: int = Field(ge=0, le=10000)


class RenderDenial(WireModel):
    code: str
    host: str | None = None

    @field_validator("code")
    @classmethod
    def safe_code(cls, value):
        if not _CODE.fullmatch(value):
            raise ValueError("invalid denial code")
        return value

    @field_validator("host")
    @classmethod
    def safe_host(cls, value):
        if value is not None and not _SAFE_HOST.fullmatch(value):
            raise ValueError("invalid denial host")
        return value


class HostCooldown(WireModel):
    host: str
    retry_at: datetime

    _host = field_validator("host")(RenderDenial.safe_host.__func__)

    @field_validator("retry_at")
    @classmethod
    def utc(cls, value):
        return utc_timestamp(value)


class RendererIdentity(WireModel):
    image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    chromium_version: str = Field(pattern=r"^[0-9]{1,4}(\.[0-9]{1,6}){3}$")
    driver_version: str = Field(pattern=_HEX64)
    seccomp_profile_sha256: str = Field(pattern=_HEX64)


class RenderResultV1(WireModel):
    schema_version: Literal[1] = 1
    request_id: UUID
    status: Literal[RENDER_STATUSES]
    final_url: str | None = None
    http_status: int | None = Field(default=None, ge=100, le=599)
    dom: str | None = Field(default=None, repr=False)
    dom_sha256: str | None = Field(default=None, pattern=_HEX64)
    counters: RenderCounters
    denials: list[RenderDenial] = Field(default_factory=list, max_length=64)
    host_cooldowns: list[HostCooldown] = Field(default_factory=list, max_length=32)
    sandbox_verified: bool = False
    renderer: RendererIdentity | None = None
    request_log_sha256: str | None = Field(default=None, pattern=_HEX64)
    started_at: datetime
    finished_at: datetime

    @field_validator("final_url")
    @classmethod
    def public_final(cls, value):
        return value if value is None else _public_url(value)

    @field_validator("started_at", "finished_at")
    @classmethod
    def utc(cls, value):
        return utc_timestamp(value)

    @model_validator(mode="after")
    def complete_content_rule(self):
        if self.status == "rendered":
            if (
                self.dom is None
                or not self.sandbox_verified
                or self.final_url is None
                or self.http_status is None
                or not 200 <= self.http_status < 300
                or self.renderer is None
            ):
                raise ValueError("only a complete, sandboxed 2xx render is accepted")
            encoded = self.dom.encode("utf-8")
            if len(encoded) > PROVEN_BUDGETS["max_dom_bytes"]:
                raise ValueError("rendered DOM exceeds the proven limit")
            if self.dom_sha256 != sha256(encoded).hexdigest():
                raise ValueError("rendered DOM digest mismatch")
        elif self.dom is not None or self.dom_sha256 is not None:
            raise ValueError("an unaccepted render carries no DOM")
        if self.finished_at < self.started_at:
            raise ValueError("render finished before it started")
        return self


# Gateway <-> renderer handoff (render network only; the renderer holds no secret).
class RenderJobV1(WireModel):
    session_id: UUID
    url: str
    render_seconds: int = Field(ge=1, le=15)
    max_dom_bytes: int = Field(ge=1024, le=PROVEN_BUDGETS["max_dom_bytes"])
    max_result_bytes: int = Field(
        ge=1024, le=PROVEN_BUDGETS["max_dom_bytes"] + RESULT_OVERHEAD_BYTES
    )

    @field_validator("url")
    @classmethod
    def public(cls, value):
        return _public_url(value)


class DriverResultV1(WireModel):
    session_id: UUID
    instance_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    status: Literal[
        "rendered",
        "render_incomplete",
        "render_failed",
        "dom_too_large",
        "renderer_timeout",
        "renderer_crashed",
        "renderer_unavailable",
    ]
    final_url: str | None = Field(default=None, max_length=16384)
    http_status: int | None = Field(default=None, ge=100, le=599)
    dom: str | None = Field(default=None, repr=False)
    settled: Literal["quiet", "ready", "timeout", "none"] = "none"
    failed_requests: int = Field(default=0, ge=0)
    error_responses: int = Field(default=0, ge=0)
    policy_denials: list[str] = Field(default_factory=list, max_length=64)
    sandbox_verified: bool = False
    detail: str | None = None

    @field_validator("policy_denials")
    @classmethod
    def codes(cls, values):
        if any(not _CODE.fullmatch(value) for value in values):
            raise ValueError("invalid policy code")
        return values

    @field_validator("detail")
    @classmethod
    def safe_detail(cls, value):
        if value is not None and not _CODE.fullmatch(value):
            raise ValueError("driver detail must be a code")
        return value

    @field_validator("dom")
    @classmethod
    def bounded_dom(cls, value):
        if value is not None and len(value.encode("utf-8")) > PROVEN_BUDGETS["max_dom_bytes"]:
            raise ValueError("driver DOM exceeds the proven limit")
        return value


class SelfTestChecks(WireModel):
    no_default_route: bool
    network_gateway_unreachable: bool
    internet_unreachable: bool
    # No global/ULA IPv6 address and no IPv6 default route on the render interface.
    ipv6_isolated: bool
    sandbox_verified: bool


class RendererBuildIdentity(WireModel):
    chromium_version: str = Field(pattern=r"^[0-9]{1,4}(\.[0-9]{1,6}){3}$")
    playwright_version: str = Field(pattern=r"^[0-9]{1,3}(\.[0-9]{1,4}){2}$")
    driver_sha256: str = Field(pattern=_HEX64)
    browser_sha256: str = Field(pattern=_HEX64)


class RendererSelfTestV1(WireModel):
    instance_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    passed: bool
    checks: SelfTestChecks
    identity: RendererBuildIdentity | None = None

    @model_validator(mode="after")
    def consistent(self):
        if self.passed != all(self.checks.model_dump().values()):
            raise ValueError("self-test verdict must follow its checks")
        return self


class HealthChecks(WireModel):
    render_network_isolated: bool
    ip_forward_disabled: bool
    renderer_self_test: bool
    renderer_locked: bool
    lock_fresh: bool


class RenderHealthV1(WireModel):
    schema_version: Literal[1] = 1
    ready: bool
    checks: HealthChecks
    failures: list[str] = Field(default_factory=list, max_length=16)
    renderer: RendererIdentity | None = None

    @model_validator(mode="after")
    def consistent(self):
        if self.ready != all(self.checks.model_dump().values()):
            raise ValueError("readiness must follow every check")
        return self


class RendererLock(WireModel):
    """config/renderer.lock.json: the only renderer build the gateway accepts."""

    format: Literal[1]
    base_image: str = Field(pattern=r"^[a-z0-9._/:-]{1,200}@sha256:[0-9a-f]{64}$")
    image_id: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    built_at: date
    max_age_days: int = Field(ge=1, le=90)
    playwright_version: str = Field(pattern=r"^[0-9]{1,3}(\.[0-9]{1,4}){2}$")
    chromium_version: str = Field(pattern=r"^[0-9]{1,4}(\.[0-9]{1,6}){3}$")
    chromium_revision: str = Field(pattern=r"^[a-z_]{1,64}-[0-9]{1,8}$")
    browser_sha256: str = Field(pattern=_HEX64)
    driver_sha256: str = Field(pattern=_HEX64)
    requirements_sha256: str = Field(pattern=_HEX64)
    seccomp_profile_sha256: str = Field(pattern=_HEX64)
    seccomp_baseline_sha256: str = Field(pattern=_HEX64)
    package_manifest_sha256: str = Field(pattern=_HEX64)

    def matches(self, build: RendererBuildIdentity) -> bool:
        return (
            build.chromium_version == self.chromium_version
            and build.playwright_version == self.playwright_version
            and build.driver_sha256 == self.driver_sha256
            and build.browser_sha256 == self.browser_sha256
        )

    def fresh(self, today: date) -> bool:
        return self.built_at <= today <= self.built_at + timedelta(days=self.max_age_days)

    def identity(self) -> RendererIdentity:
        return RendererIdentity(
            image_digest=self.image_id,
            chromium_version=self.chromium_version,
            driver_version=self.driver_sha256,
            seccomp_profile_sha256=self.seccomp_profile_sha256,
        )
