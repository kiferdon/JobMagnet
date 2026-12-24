"""Static local rules and narrowly scoped runtime secrets."""

from collections.abc import Mapping
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator

from .config_live import LiveConfig
from .contracts.base import WireModel
from .contracts.matching import Profile

SERVICES = ("telegram_reader", "web_reader", "matcher", "telegram_bot", "application_writer")


class SourceConfig(WireModel):
    id: str = Field(min_length=1)
    type: str
    enabled: bool = True

    @field_validator("type")
    @classmethod
    def known_source_type(cls, value):
        if value not in {"telegram", "web"}:
            raise ValueError("unsupported source type")
        return value


class RetrySettings(WireModel):
    max_attempts: int = Field(default=5, ge=1, le=100)
    delays_seconds: list[int] = Field(default_factory=lambda: [1, 5, 30, 120])

    @model_validator(mode="after")
    def valid_delays(self):
        if (
            len(self.delays_seconds) != self.max_attempts - 1
            or any(delay <= 0 for delay in self.delays_seconds)
            or self.delays_seconds != sorted(self.delays_seconds)
        ):
            raise ValueError("retry delays must be positive, increasing, and match attempt count")
        return self


class AppConfig(WireModel):
    owner_id: str = Field(min_length=1)
    timezone: str = "Asia/Yekaterinburg"
    sources: list[SourceConfig]
    profiles: list[Profile]
    retry: RetrySettings = Field(default_factory=RetrySettings)
    concurrency: int = Field(default=1, ge=1, le=32)
    lease_seconds: int = Field(default=60, ge=1)
    connect_timeout_seconds: int = Field(default=10, ge=1)
    poll_interval_seconds: int = Field(default=1, ge=1)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("timezone must be a known IANA timezone") from None
        return value

    @model_validator(mode="after")
    def unique_ids(self):
        for items in (self.sources, self.profiles):
            if len({item.id for item in items}) != len(items):
                raise ValueError("duplicate source or profile ID")
        return self


class DatabaseSettings(WireModel):
    dsn: SecretStr
    schema_name: str
    connect_timeout_seconds: int = 10

    @field_validator("schema_name")
    @classmethod
    def known_schema(cls, value):
        if value not in SERVICES:
            raise ValueError("unsupported service schema")
        return value


class BrokerSettings(WireModel):
    url: SecretStr
    connect_timeout_seconds: int = 10


class ServiceSettings(WireModel):
    service: str
    database: DatabaseSettings
    broker: BrokerSettings
    config: AppConfig | LiveConfig


def load_config(path: Path, environ: Mapping[str, str]) -> AppConfig | LiveConfig:
    del environ
    try:
        import json

        raw = path.read_bytes()
        value = json.loads(raw)
        if isinstance(value, dict) and value.get("mode") == "live":
            from .config_live import load_live_config

            return load_live_config(path)
        return AppConfig.model_validate_json(raw)
    except (OSError, ValueError) as error:
        if isinstance(error, OSError):
            raise ValueError("configuration file could not be read") from None
        # Pydantic errors have input details disabled, including nested models.
        raise ValueError(str(error)) from None


def service_settings(
    config: AppConfig | LiveConfig, service: str, environ: Mapping[str, str]
) -> ServiceSettings:
    if service not in SERVICES:
        raise ValueError("unsupported service")
    if isinstance(config, LiveConfig) and config.role not in {"all", service}:
        raise ValueError("live configuration belongs to another service")
    for name in ("JOB_WATCHER_DATABASE_DSN", "JOB_WATCHER_BROKER_URL"):
        if not environ.get(name):
            raise ValueError(f"missing required {name}")
    return ServiceSettings(
        service=service,
        config=config,
        database=DatabaseSettings(
            dsn=SecretStr(environ["JOB_WATCHER_DATABASE_DSN"]),
            schema_name=service,
            connect_timeout_seconds=config.connect_timeout_seconds,
        ),
        broker=BrokerSettings(
            url=SecretStr(environ["JOB_WATCHER_BROKER_URL"]),
            connect_timeout_seconds=config.connect_timeout_seconds,
        ),
    )
