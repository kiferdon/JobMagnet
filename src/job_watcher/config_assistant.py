"""Owner conversation settings, separate from matching and CV inference."""

from pydantic import Field, model_validator

from .contracts.base import WireModel


class AssistantSettings(WireModel):
    enabled: bool = False
    model: str = Field(default="gpt-6.1-sol", min_length=1, max_length=100)
    reasoning: str = Field(default="low", pattern=r"^(low|medium|high|xhigh)$")
    timeout_seconds: int = Field(default=180, ge=1, le=600)
    lease_seconds: int = Field(default=600, ge=60, le=3600)
    max_attempts: int = Field(default=5, ge=1, le=10)
    max_message_characters: int = Field(default=20000, ge=1000, le=50000)
    max_input_characters: int = Field(default=50000, ge=2000, le=150000)
    history_turns: int = Field(default=12, ge=1, le=30)
    daily_request_limit: int | None = Field(default=None, ge=1)
    daily_token_budget: int | None = Field(default=None, ge=1000)
    read_enabled: bool = True
    max_read_rounds: int = Field(default=4, ge=1, le=6)

    @model_validator(mode="after")
    def enough_lease(self):
        if self.lease_seconds <= self.timeout_seconds + 30:
            raise ValueError("assistant lease must cover inference and settlement")
        return self
