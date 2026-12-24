"""Local document-generation settings; no file paths enter event contracts."""

from pathlib import Path

from pydantic import Field, model_validator

from .contracts.base import WireModel


class WriterSettings(WireModel):
    enabled: bool = False
    experience_file: Path = Field(default=Path("my/experience.md"), repr=False)
    template_directory: Path = Field(default=Path("private/writer/templates"), repr=False)
    phrasebook_file: Path = Field(default=Path("my/phrasebook.json"), repr=False)
    artifact_directory: Path = Field(default=Path("private/writer/artifacts"), repr=False)
    service_token_file: Path | None = Field(default=None, repr=False)
    daily_request_limit: int | None = Field(default=10, ge=1, le=1000)
    daily_token_budget: int | None = Field(default=50000, ge=1000)
    timeout_seconds: int = Field(default=180, ge=1, le=600)
    lease_seconds: int = Field(default=600, ge=60, le=3600)
    max_attempts: int = Field(default=5, ge=1, le=10)
    max_input_characters: int = Field(default=100000, ge=1000, le=500000)
    model: str = Field(default="gpt-6.2-sol", min_length=1, max_length=100)
    reasoning: str = Field(default="low", pattern=r"^(low|medium|high)$")
    validation_model: str = Field(default="gpt-6.2-sol", min_length=1, max_length=100)
    validation_reasoning: str = Field(default="xhigh", pattern=r"^(low|medium|high|xhigh)$")
    validation_timeout_seconds: int = Field(default=600, ge=1, le=1200)
    correction_limit: int = Field(default=3, ge=0, le=10)
    repair_limit: int = Field(default=1, ge=0, le=1)
    compiler_image: str = Field(default="jobmagnique-latex:local", min_length=1, max_length=200)
    compiler_timeout_seconds: int = Field(default=60, ge=1, le=180)
    artifact_max_bytes: int = Field(default=20971520, ge=1024, le=52428800)
    port: int = Field(default=8790, ge=1024, le=65535)

    @model_validator(mode="after")
    def sufficient_lease(self):
        if (
            self.lease_seconds
            <= (self.repair_limit + 1) * (self.timeout_seconds + self.compiler_timeout_seconds) + 30
        ):
            raise ValueError("writer lease must cover inference, compilation and settlement")
        return self
