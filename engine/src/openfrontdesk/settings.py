from pathlib import Path
from typing import Literal, Self

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OFD_", env_file=".env", extra="ignore")

    database_url: str = "sqlite+aiosqlite:///./openfrontdesk.db"
    business_profile: Path = Path("businesses/clinica-los-canelos/profile.yaml")

    # 127.0.0.1 rather than localhost: on some systems localhost tries IPv6 first and stalls.
    backend_url: str = "http://127.0.0.1:8001"
    backend_timeout_s: float = 10.0

    openai_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("OFD_OPENAI_API_KEY", "OPENAI_API_KEY")
    )
    anthropic_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("OFD_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
    )
    # A model named "claude-..." runs on Anthropic; any other on OpenAI. Left unset, both are
    # Claude Haiku 5.5 when there's an Anthropic key, and gpt-6.1-terra otherwise.
    llm_model: str = ""
    judge_model: str = ""
    # For reasoning models. Lower is faster; unset it for models without it.
    llm_reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = "low"
    judge_reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = "low"
    max_agent_steps: int = 8

    @field_validator("llm_reasoning_effort", "judge_reasoning_effort", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        """`OFD_LLM_REASONING_EFFORT=` in a .env file is how the example says to turn it off."""
        return None if value == "" else value

    tool_timeout_s: float = 20.0
    # A customer waiting longer than this gets a handoff instead of a reply.
    turn_timeout_s: float = 45.0

    # Integrations that open conversations on a verified channel (WhatsApp, SMS, voice) send
    # this in X-Integration-Key. Unset, those channels are off and only web chats open.
    integration_key: SecretStr | None = None
    # The staff endpoints (listing and reading conversations, taking one over, replying, handing
    # it back) need this as a bearer token. Unset, they are off.
    staff_key: SecretStr | None = None

    otlp_endpoint: str | None = None
    # Off keeps what customers wrote, and the tool data about them, out of the traces.
    trace_content: bool = True
    cors_origins: list[str] = ["http://localhost:3000"]

    @model_validator(mode="after")
    def _default_models(self) -> Self:
        # Haiku was the fastest assistant measured and matched every label as a judge, at the
        # lowest price (docs/eval-results.md). gpt-6.1-terra keeps an OpenAI-only setup
        # working: it's what OpenAI replaced gpt-5-mini with.
        default = "claude-haiku-5-5" if self.anthropic_api_key else "gpt-6.1-terra"
        self.llm_model = self.llm_model or default
        self.judge_model = self.judge_model or default
        return self
