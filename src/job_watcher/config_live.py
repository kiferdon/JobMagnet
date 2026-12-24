"""Explicit opt-in live settings; secrets are referenced, never embedded."""

from pathlib import Path
import re
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from .contracts.base import WireModel
from .contracts.live import FIELD_OPERATORS, LiveProfile
from .contracts.semantic import CodexSettings, JevSettings
from .contracts.company import CompanyLinks
from .config_delivery import DigestSchedule, HealthReportSchedule, MatchThresholds
from .config_writer import WriterSettings
from .config_assistant import AssistantSettings
from .config_filtering import AdmissionSettings
from .config_content import ContentSettings


def validate_profile_coverage(profile: LiveProfile, declared_fields: set[str]) -> list[str]:
    represented = {
        rule.field for rule in profile.required + profile.stop_factors + profile.preferences
    }
    return sorted(declared_fields - represented - set(profile.informational_fields))


class LiveRetry(WireModel):
    max_attempts: int = Field(default=5, ge=1, le=100)
    delays_seconds: list[int] = Field(default_factory=lambda: [1, 5, 30, 120])

    @model_validator(mode="after")
    def delays(self):
        if (
            len(self.delays_seconds) != self.max_attempts - 1
            or any(v <= 0 for v in self.delays_seconds)
            or self.delays_seconds != sorted(self.delays_seconds)
        ):
            raise ValueError("invalid retry delays")
        return self


class QuietHours(WireModel):
    enabled: bool = True
    start: str = "23:00"
    end: str = "08:00"

    @field_validator("start", "end")
    @classmethod
    def valid_time(cls, value):
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
            raise ValueError("time must use HH:MM")
        return value

    @model_validator(mode="after")
    def distinct(self):
        if self.enabled and self.start == self.end:
            raise ValueError("quiet window must not be a full day")
        return self


class LiveSource(WireModel):
    id: str = Field(min_length=1, max_length=200)
    type: Literal["telegram"] = "telegram"
    enabled: bool = True
    address: str = Field(min_length=1)
    peer_id: int | None = None
    collection_reviewed: bool = False

    @field_validator("address")
    @classmethod
    def valid_address(cls, value):
        if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", value):
            raise ValueError("source must be an explicit Telegram username")
        return value

    @field_validator("peer_id")
    @classmethod
    def nonzero_peer(cls, value):
        if value == 0:
            raise ValueError("peer ID must be nonzero")
        return value


class ReaderLimits(WireModel):
    page_size: int = Field(default=100, ge=1, le=100)
    catchup_interval_seconds: int = Field(default=30, ge=1, le=3600)
    edit_scan_interval_seconds: int = Field(default=300, ge=30)
    edit_window_hours: int = Field(default=168, ge=1, le=8760)
    request_timeout_seconds: int = Field(default=10, ge=1, le=120)
    warning_failures: int = Field(default=3, ge=1)
    stale_scan_seconds: int = Field(default=900, ge=60)


class DeliveryLimits(WireModel):
    request_timeout_seconds: int = Field(default=10, ge=1, le=120)
    lease_seconds: int = Field(default=60, ge=10, le=3600)
    max_utf16_units: int = Field(default=4000, ge=256, le=4000)
    minimum_interval_seconds: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def lease_exceeds_timeout(self):
        if self.lease_seconds <= 2 * self.request_timeout_seconds + 5:
            raise ValueError("delivery lease must cover identity/send timeouts plus persistence")
        return self


class LiveConfig(WireModel):
    mode: Literal["live"]
    role: Literal[
        "all", "telegram_reader", "web_reader", "matcher", "telegram_bot", "application_writer"
    ] = "all"
    approved_profiles: dict[str, int] = Field(default_factory=dict, repr=False)
    # Bot-only: countries offered by the owner's location setting.
    location_countries: list[str] = Field(default_factory=list, max_length=250)
    notification_bot_id: int | None = Field(default=None, gt=0)
    owner_user_id: int | None = Field(default=None, gt=0)
    application_owner_id: str | None = Field(default=None, min_length=1, max_length=100, repr=False)
    destination_chat_id: int | None = Field(default=None, gt=0)
    timezone: str = "Asia/Yekaterinburg"
    sources: list[LiveSource]
    profiles: list[LiveProfile] = Field(repr=False)
    reader_enabled: bool = False
    notifications_enabled: bool = False
    quiet_hours: QuietHours | None = None
    reader_limits: ReaderLimits = Field(default_factory=ReaderLimits)
    delivery_limits: DeliveryLimits = Field(default_factory=DeliveryLimits)
    retry: LiveRetry = Field(default_factory=LiveRetry)
    concurrency: int = Field(default=1, ge=1, le=32)
    lease_seconds: int = Field(default=60, ge=1)
    connect_timeout_seconds: int = Field(default=10, ge=1)
    poll_interval_seconds: int = Field(default=1, ge=1)
    reader_credentials_file: Path | None = Field(default=None, repr=False)
    bot_credentials_file: Path | None = Field(default=None, repr=False)
    session_directory: Path = Field(default=Path("private/telegram-session"), repr=False)
    aliases: dict[str, dict[str, list[str]]] = Field(default_factory=dict, repr=False)
    scored_monitoring: bool = False
    match_thresholds: MatchThresholds | None = None
    digest_schedule: DigestSchedule = Field(default_factory=DigestSchedule)
    health_report: HealthReportSchedule = Field(default_factory=HealthReportSchedule)
    urgent_override_quiet_hours: bool = False
    codex: CodexSettings = Field(default_factory=CodexSettings)
    jev: JevSettings = Field(default_factory=JevSettings)
    admission: AdmissionSettings = Field(default_factory=AdmissionSettings)
    content: ContentSettings = Field(default_factory=ContentSettings)
    writer: WriterSettings = Field(default_factory=WriterSettings)
    assistant: AssistantSettings = Field(default_factory=AssistantSettings)
    writer_artifact_credentials_file: Path | None = Field(default=None, repr=False)
    source_labels: dict[str, str] = Field(default_factory=dict)
    hirify_enabled: bool = False
    hirify_credentials_file: Path | None = Field(default=None, repr=False)
    hirify_cache_seconds: int = Field(default=86400, ge=60, le=604800)
    hirify_request_timeout_seconds: int = Field(default=10, ge=1, le=120)
    hirify_minimum_interval_seconds: int = Field(default=1, ge=1, le=3600)
    hirify_webhook_enabled: bool = False
    hirify_webhook_secret_file: Path | None = Field(default=None, repr=False)
    hirify_webhook_port: int = Field(default=8788, ge=1024, le=65535)
    company_links: dict[str, CompanyLinks] = Field(default_factory=dict)
    company_link_timeout_seconds: int = Field(default=2, ge=1, le=10)
    company_link_cache_seconds: int = Field(default=604800, ge=60, le=2592000)

    @field_validator("company_links")
    @classmethod
    def unique_company_names(cls, value):
        names = [" ".join(name.split()).casefold() for name in value]
        if any(not name for name in names) or len(names) != len(set(names)):
            raise ValueError("company names must be nonempty and unique ignoring case")
        return value

    @property
    def owner_id(self):
        return (
            str(self.owner_user_id)
            if self.owner_user_id
            else (self.application_owner_id or "unbound")
        )

    @field_validator("timezone")
    @classmethod
    def iana_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown IANA timezone") from None
        return value

    @model_validator(mode="after")
    def validate_activation(self):
        if self.assistant.enabled and (
            self.role not in {"all", "telegram_bot"}
            or self.owner_user_id is None
            or self.notification_bot_id is None
            or self.destination_chat_id != self.owner_user_id
        ):
            raise ValueError(
                "assistant requires an explicit private owner binding in bot configuration"
            )
        if (
            any(r.field == "work_options" for p in self.profiles if p.enabled for r in p.required)
            and not self.codex.enabled
        ):
            raise ValueError("complete work options require semantic matching")
        if self.writer.enabled and self.role not in {"all", "application_writer"}:
            raise ValueError("private writer settings belong only to application writer")
        if self.match_thresholds is not None:
            object.__setattr__(self, "scored_monitoring", True)
        if self.digest_schedule.enabled and self.match_thresholds is None:
            raise ValueError("scheduled digests require numeric match thresholds")
        if self.codex.enabled and (
            self.role not in {"all", "matcher"}
            or not any(p.enabled for p in self.profiles)
            or any(
                p.enabled
                and (not p.reviewed or validate_profile_coverage(p, set(p.declared_fields)))
                for p in self.profiles
            )
        ):
            raise ValueError("Codex requires active, reviewed profiles in matcher only")
        if self.jev.enabled and (not self.codex.enabled or self.role not in {"all", "matcher"}):
            raise ValueError("the Jev pre-filter runs beside Codex in matcher only")
        if self.hirify_webhook_enabled and (
            not self.hirify_enabled or self.hirify_webhook_secret_file is None
        ):
            raise ValueError("Hirify webhook receiver requires API setup and its secret")
        if self.hirify_enabled and (
            self.role not in {"all", "web_reader"}
            or self.hirify_credentials_file is None
            or self.lease_seconds <= 2 * self.hirify_request_timeout_seconds + 5
        ):
            raise ValueError("Hirify requires scoped credentials and a sufficient job lease")
        if self.role not in {"all", "web_reader"} and self.hirify_credentials_file is not None:
            raise ValueError("Hirify credentials belong only to web reader")
        if self.role not in {"all", "web_reader"} and self.content.rendering.enabled:
            raise ValueError("rendering belongs only to web reader")
        if any(
            not key or type(version) is not int or version < 1
            for key, version in self.approved_profiles.items()
        ):
            raise ValueError("invalid approved profile manifest")
        if self.role not in {"all", "matcher"} and (self.profiles or self.aliases):
            raise ValueError("profile contents belong only to matcher")
        if self.role != "telegram_bot" and (self.approved_profiles or self.location_countries):
            raise ValueError("profile manifest belongs only to notification service")
        if len(set(self.location_countries)) != len(self.location_countries) or any(
            not re.fullmatch(r"[A-Z]{2}", code) for code in self.location_countries
        ):
            raise ValueError("location countries require unique country codes")
        for entries in (self.sources, self.profiles):
            if len({entry.id for entry in entries}) != len(entries):
                raise ValueError("duplicate source or profile ID")
        peers = [s.peer_id for s in self.sources if s.peer_id is not None]
        if len(set(peers)) != len(peers):
            raise ValueError("duplicate Telegram peer")
        if len({s.address.casefold() for s in self.sources}) != len(self.sources):
            raise ValueError("duplicate Telegram source address")
        if not set(self.aliases) <= set(FIELD_OPERATORS) | {"company"}:
            raise ValueError("unsupported alias field")
        if self.reader_enabled:
            for source in self.sources:
                if source.enabled and (source.peer_id is None or not source.collection_reviewed):
                    raise ValueError("live source requires a pinned peer and collection review")
        if self.notifications_enabled:
            if (
                self.owner_user_id is None
                or self.notification_bot_id is None
                or self.destination_chat_id != self.owner_user_id
                or self.quiet_hours is None
            ):
                raise ValueError(
                    "notifications require owner/private destination and explicit policy"
                )
            if not any(p.enabled for p in self.profiles) and not (
                self.role == "telegram_bot" and self.approved_profiles
            ):
                raise ValueError("notifications require an active profile")
            for profile in self.profiles:
                if profile.enabled and (
                    not profile.reviewed
                    or validate_profile_coverage(profile, set(profile.declared_fields))
                ):
                    raise ValueError("profile translation requires complete coverage and review")
        return self


def load_live_config(path: Path) -> LiveConfig:
    try:
        import json

        data = json.loads(path.read_bytes())
        directory = data.pop("profile_directory", None)
        selected = data.pop("active_profiles", None)
        if directory is not None or selected is not None:
            if (
                not isinstance(directory, str)
                or not directory
                or not isinstance(selected, list)
                or not selected
                or "profiles" in data
                or data.get("role", "all") != "all"
                or any(
                    not isinstance(ident, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", ident)
                    for ident in selected
                )
                or len(set(selected)) != len(selected)
            ):
                raise ValueError("invalid profile file selection")
            base = (path.parent / directory).resolve()
            profiles = []
            for ident in selected:
                profile_path = base / f"{ident}.json"
                if profile_path.is_symlink():
                    raise ValueError("profile file must not be a symlink")
                raw_profile = json.loads(profile_path.read_bytes())
                profile = LiveProfile.model_validate_json(json.dumps(raw_profile))
                if profile.id != ident or not profile.enabled or not profile.reviewed:
                    raise ValueError(
                        "selected profile must have matching ID and be reviewed/enabled"
                    )
                profiles.append(raw_profile)
            data["profiles"] = profiles
        from .config_search import resolve_search_profiles

        data = resolve_search_profiles(data, path.parent)
        return LiveConfig.model_validate_json(json.dumps(data))
    except (OSError, ValueError, TypeError, AttributeError):
        raise ValueError("live configuration is invalid or unreadable") from None
