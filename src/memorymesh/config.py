"""Application settings and multi-provider registry configuration."""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, BaseModel, BeforeValidator, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ReasoningEffort = Literal["none", "minimal", "low", "medium", "high"]
_REASONING_DEFAULT_MAX_TOKENS = 1500
_REASONING_MODEL_MARKERS = (
    "gpt-oss",
    "gemini-2.5",
    "gemini-3",
    "gemini-4",
    "gemma-4",
    "deepseek-r1",
    "magistral",
    "qwen3",
    "nemotron",
)


def _empty_to_none(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _is_reasoning_model(model: str) -> bool:
    lowered = model.strip().lower()
    return any(marker in lowered for marker in _REASONING_MODEL_MARKERS)


def _resolve_provider_limits(
    *,
    provider_name: str,
    model: str,
    configured_max_tokens: int | None,
    configured_effort: ReasoningEffort | None,
    default_max_tokens: int,
) -> tuple[int, ReasoningEffort | None]:
    """Choose per-provider token budget and reasoning effort from config + model family."""
    lowered = model.strip().lower()
    if configured_max_tokens is not None:
        max_tokens = configured_max_tokens
    elif provider_name == "mistral" and "mistral-small-2603" in lowered:
        # Mistral Small 4 defaults to fast instruct ("none"); no hidden reasoning overhead.
        max_tokens = default_max_tokens
    elif _is_reasoning_model(lowered):
        max_tokens = max(default_max_tokens, _REASONING_DEFAULT_MAX_TOKENS)
    else:
        max_tokens = default_max_tokens

    if configured_effort is not None:
        effort: ReasoningEffort | None = configured_effort
    elif provider_name == "mistral" and "mistral-small-2603" in lowered:
        # Mistral Small 4 API accepts 'none' or 'high' (no 'low' tier).
        effort = "none"
    elif provider_name == "nvidia_nim" and "nemotron" in lowered:
        # NVIDIA NIM Nemotron uses chat_template_kwargs rather than OpenAI reasoning_effort.
        effort = None
    elif _is_reasoning_model(lowered):
        effort = "low"
    else:
        effort = None
    return max_tokens, effort


OptionalMaxTokens = Annotated[
    Annotated[int, Field(ge=64, le=16384)] | None,
    BeforeValidator(_empty_to_none),
]
OptionalReasoningEffort = Annotated[ReasoningEffort | None, BeforeValidator(_empty_to_none)]


class ProviderConfig(BaseModel):
    """Configuration entry for a single LLM provider in the failover registry."""

    name: str
    provider_type: Literal["gemini", "openai_compatible"]
    base_url: str | None = None
    model: str = ""
    api_key_env_var: str
    priority: int = Field(ge=1)
    enabled: bool = False
    max_tokens: int = Field(default=512, ge=64, le=16384)
    reasoning_effort: ReasoningEffort | None = None
    in_failover_chain: bool = True
    retired: bool = False
    docs_url: str = ""
    rate_limit_note: str = ""


class Settings(BaseSettings):
    """Typed runtime settings loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
        populate_by_name=True,
    )

    # Core app & storage
    MEMORYMESH_ENV: str = "development"
    MEMORYMESH_DB_PATH: str = "data/memorymesh.db"
    MEMORYMESH_LOG_LEVEL: str = "INFO"

    # Policy, guardrails & engine
    MEMORYMESH_MIN_TRUST_THRESHOLD: float = Field(default=0.35, ge=0.0, le=1.0)
    MEMORYMESH_MAX_INPUT_CHARS: int = Field(default=2000, ge=50, le=50000)
    MEMORYMESH_MAX_CANDIDATES: int = Field(default=10, ge=1, le=50)
    MEMORYMESH_DEFAULT_TIMEOUT_SECONDS: float = Field(default=15.0, gt=0.0, le=120.0)
    MEMORYMESH_PROVIDER_COOLDOWN_SECONDS: int = Field(default=60, ge=1, le=3600)
    MEMORYMESH_MAX_SCHEMA_RETRIES: int = Field(default=1, ge=0, le=3)
    MEMORYMESH_LLM_TEMPERATURE: float = Field(default=0.0, ge=0.0, le=2.0)
    MEMORYMESH_LLM_MAX_TOKENS: int = Field(default=512, ge=64, le=8192)
    MEMORYMESH_EXTRACT_PROMPT_NAME: str = "extract_v1"
    MEMORYMESH_DECIDE_PROMPT_NAME: str = "decide_v2"
    MEMORYMESH_RUNS_DIR: str = "runs"
    MEMORYMESH_DAILY_LLM_CALL_CAP: int = Field(default=500, ge=1, le=100000)
    MEMORYMESH_REPLAY: bool = False
    MEMORYMESH_RECORD: bool = False
    MEMORYMESH_REPLAY_FIXTURES_PATH: str = "fixtures/llm_replay/demo_fixtures.json"

    # API surface, rate limits & demo gating (security defaults: off)
    MEMORYMESH_ENABLE_DEMO_ENDPOINTS: bool = False
    MEMORYMESH_ENABLE_API_DOCS: bool = False
    MEMORYMESH_RATE_LIMIT_INGEST_PER_MIN: int = Field(default=30, ge=1, le=10000)
    MEMORYMESH_RATE_LIMIT_QUERY_PER_MIN: int = Field(default=60, ge=1, le=10000)
    MEMORYMESH_MAX_REQUEST_BYTES: int = Field(default=65536, ge=1024, le=1048576)

    # Provider 1: Google Gemini
    GEMINI_API_KEY: SecretStr | None = None
    GEMINI_MODEL: str = ""
    GEMINI_ENABLED: bool = False
    GEMINI_PRIORITY: int = 1
    GEMINI_MAX_TOKENS: OptionalMaxTokens = None
    GEMINI_REASONING_EFFORT: OptionalReasoningEffort = None

    # Provider 2: Groq
    GROQ_API_KEY: SecretStr | None = None
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"
    GROQ_MODEL: str = ""
    GROQ_ENABLED: bool = False
    GROQ_PRIORITY: int = 2
    GROQ_MAX_TOKENS: OptionalMaxTokens = None
    GROQ_REASONING_EFFORT: OptionalReasoningEffort = None

    # Provider 3: Cerebras
    CEREBRAS_API_KEY: SecretStr | None = None
    CEREBRAS_BASE_URL: str = "https://api.cerebras.ai/v1"
    CEREBRAS_MODEL: str = ""
    CEREBRAS_ENABLED: bool = False
    CEREBRAS_PRIORITY: int = 3
    CEREBRAS_MAX_TOKENS: OptionalMaxTokens = None
    CEREBRAS_REASONING_EFFORT: OptionalReasoningEffort = None

    # Provider 4: NVIDIA NIM
    NVIDIA_API_KEY: SecretStr | None = None
    NVIDIA_BASE_URL: str = "https://integrate.api.nvidia.com/v1"
    NVIDIA_MODEL: str = Field(
        default="",
        validation_alias=AliasChoices("NVIDIA_MODEL", "NVIDIA_NIM_MODEL"),
    )
    NVIDIA_ENABLED: bool = Field(
        default=False,
        validation_alias=AliasChoices("NVIDIA_ENABLED", "NVIDIA_NIM_ENABLED"),
    )
    NVIDIA_PRIORITY: int = Field(
        default=4,
        validation_alias=AliasChoices("NVIDIA_PRIORITY", "NVIDIA_NIM_PRIORITY"),
    )
    NVIDIA_MAX_TOKENS: OptionalMaxTokens = Field(
        default=None,
        validation_alias=AliasChoices("NVIDIA_MAX_TOKENS", "NVIDIA_NIM_MAX_TOKENS"),
    )
    NVIDIA_REASONING_EFFORT: OptionalReasoningEffort = Field(
        default=None,
        validation_alias=AliasChoices("NVIDIA_REASONING_EFFORT", "NVIDIA_NIM_REASONING_EFFORT"),
    )
    NVIDIA_ALLOW_IN_FAILOVER: bool = Field(
        default=False,
        validation_alias=AliasChoices("NVIDIA_ALLOW_IN_FAILOVER", "NVIDIA_NIM_ALLOW_IN_FAILOVER"),
    )

    # Provider 5: OpenRouter (:free)
    OPENROUTER_API_KEY: SecretStr | None = None
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
    OPENROUTER_MODEL: str = ""
    OPENROUTER_ENABLED: bool = False
    OPENROUTER_PRIORITY: int = 5
    OPENROUTER_MAX_TOKENS: OptionalMaxTokens = None
    OPENROUTER_REASONING_EFFORT: OptionalReasoningEffort = None

    # Provider 6: Mistral AI
    MISTRAL_API_KEY: SecretStr | None = None
    MISTRAL_BASE_URL: str = "https://api.mistral.ai/v1"
    MISTRAL_MODEL: str = ""
    MISTRAL_ENABLED: bool = False
    MISTRAL_PRIORITY: int = 6
    MISTRAL_MAX_TOKENS: OptionalMaxTokens = None
    MISTRAL_REASONING_EFFORT: OptionalReasoningEffort = None

    # Provider 7: Hugging Face Router
    HF_TOKEN: SecretStr | None = None
    HF_BASE_URL: str = "https://router.huggingface.co/v1"
    HF_MODEL: str = Field(
        default="",
        validation_alias=AliasChoices("HF_MODEL", "HUGGINGFACE_MODEL"),
    )
    HF_ENABLED: bool = Field(
        default=False,
        validation_alias=AliasChoices("HF_ENABLED", "HUGGINGFACE_ENABLED"),
    )
    HF_PRIORITY: int = Field(
        default=7,
        validation_alias=AliasChoices("HF_PRIORITY", "HUGGINGFACE_PRIORITY"),
    )
    HF_MAX_TOKENS: OptionalMaxTokens = Field(
        default=None,
        validation_alias=AliasChoices("HF_MAX_TOKENS", "HUGGINGFACE_MAX_TOKENS"),
    )
    HF_REASONING_EFFORT: OptionalReasoningEffort = Field(
        default=None,
        validation_alias=AliasChoices("HF_REASONING_EFFORT", "HUGGINGFACE_REASONING_EFFORT"),
    )

    # Provider 8: GitHub Models (retired July 30, 2026; catalog returns a static OK stub)
    GITHUB_TOKEN: SecretStr | None = None
    GITHUB_BASE_URL: str = "https://models.github.ai/inference"
    GITHUB_MODEL: str = Field(
        default="",
        validation_alias=AliasChoices("GITHUB_MODEL", "GITHUB_MODELS_MODEL"),
    )
    GITHUB_ENABLED: bool = Field(
        default=False,
        validation_alias=AliasChoices("GITHUB_ENABLED", "GITHUB_MODELS_ENABLED"),
    )
    GITHUB_PRIORITY: int = Field(
        default=8,
        validation_alias=AliasChoices("GITHUB_PRIORITY", "GITHUB_MODELS_PRIORITY"),
    )
    GITHUB_MAX_TOKENS: OptionalMaxTokens = Field(
        default=None,
        validation_alias=AliasChoices("GITHUB_MAX_TOKENS", "GITHUB_MODELS_MAX_TOKENS"),
    )
    GITHUB_REASONING_EFFORT: OptionalReasoningEffort = Field(
        default=None,
        validation_alias=AliasChoices("GITHUB_REASONING_EFFORT", "GITHUB_MODELS_REASONING_EFFORT"),
    )

    @model_validator(mode="after")
    def _validate_replay_modes(self) -> Settings:
        if self.MEMORYMESH_REPLAY and self.MEMORYMESH_RECORD:
            raise ValueError("MEMORYMESH_REPLAY and MEMORYMESH_RECORD cannot both be True.")
        return self

    def get_secret_value(self, env_var: str) -> str | None:
        """Return raw API key value without logging or exposing `.env`."""
        field_val = getattr(self, env_var, None)
        if isinstance(field_val, SecretStr):
            raw = field_val.get_secret_value().strip()
            if raw:
                return raw
        env_raw = os.environ.get(env_var, "").strip()
        return env_raw or None

    def _build_provider(
        self,
        *,
        name: str,
        provider_type: Literal["gemini", "openai_compatible"],
        base_url: str | None,
        model: str,
        api_key_env_var: str,
        priority: int,
        enabled: bool,
        configured_max_tokens: int | None,
        configured_effort: ReasoningEffort | None,
        docs_url: str,
        rate_limit_note: str,
        in_failover_chain: bool = True,
        retired: bool = False,
    ) -> ProviderConfig:
        max_tokens, effort = _resolve_provider_limits(
            provider_name=name,
            model=model,
            configured_max_tokens=configured_max_tokens,
            configured_effort=configured_effort,
            default_max_tokens=self.MEMORYMESH_LLM_MAX_TOKENS,
        )
        return ProviderConfig(
            name=name,
            provider_type=provider_type,
            base_url=base_url,
            model=model.strip(),
            api_key_env_var=api_key_env_var,
            priority=priority,
            enabled=False if retired else enabled,
            max_tokens=max_tokens,
            reasoning_effort=effort,
            in_failover_chain=False if retired else in_failover_chain,
            retired=retired,
            docs_url=docs_url,
            rate_limit_note=rate_limit_note,
        )

    def get_provider_registry(self) -> list[ProviderConfig]:
        """Return all configured candidate providers sorted by ascending priority."""
        providers = [
            self._build_provider(
                name="gemini",
                provider_type="gemini",
                base_url=None,
                model=self.GEMINI_MODEL,
                api_key_env_var="GEMINI_API_KEY",
                priority=self.GEMINI_PRIORITY,
                enabled=self.GEMINI_ENABLED,
                configured_max_tokens=self.GEMINI_MAX_TOKENS,
                configured_effort=self.GEMINI_REASONING_EFFORT,
                docs_url="https://ai.google.dev/gemini-api/docs",
                rate_limit_note="Free tier per project; check AI Studio dashboard.",
            ),
            self._build_provider(
                name="groq",
                provider_type="openai_compatible",
                base_url=self.GROQ_BASE_URL.strip(),
                model=self.GROQ_MODEL,
                api_key_env_var="GROQ_API_KEY",
                priority=self.GROQ_PRIORITY,
                enabled=self.GROQ_ENABLED,
                configured_max_tokens=self.GROQ_MAX_TOKENS,
                configured_effort=self.GROQ_REASONING_EFFORT,
                docs_url="https://console.groq.com/docs/rate-limits",
                rate_limit_note="Typically ~30 RPM / 1k-14.4k RPD depending on model.",
            ),
            self._build_provider(
                name="cerebras",
                provider_type="openai_compatible",
                base_url=self.CEREBRAS_BASE_URL.strip(),
                model=self.CEREBRAS_MODEL,
                api_key_env_var="CEREBRAS_API_KEY",
                priority=self.CEREBRAS_PRIORITY,
                enabled=self.CEREBRAS_ENABLED,
                configured_max_tokens=self.CEREBRAS_MAX_TOKENS,
                configured_effort=self.CEREBRAS_REASONING_EFFORT,
                docs_url="https://cerebras-inference.mintlify.site/",
                rate_limit_note="Shared/trial tier typically ~5 RPM; avoid bulk evals.",
            ),
            self._build_provider(
                name="nvidia_nim",
                provider_type="openai_compatible",
                base_url=self.NVIDIA_BASE_URL.strip(),
                model=self.NVIDIA_MODEL,
                api_key_env_var="NVIDIA_API_KEY",
                priority=self.NVIDIA_PRIORITY,
                enabled=self.NVIDIA_ENABLED,
                configured_max_tokens=self.NVIDIA_MAX_TOKENS,
                configured_effort=self.NVIDIA_REASONING_EFFORT,
                docs_url="https://docs.nvidia.com/nim/",
                rate_limit_note=(
                    "Supported via OpenAI-compatible API; disabled in default failover "
                    "(tested model unusable: 100/101 calls failed)."
                ),
                in_failover_chain=self.NVIDIA_ALLOW_IN_FAILOVER,
            ),
            self._build_provider(
                name="openrouter",
                provider_type="openai_compatible",
                base_url=self.OPENROUTER_BASE_URL.strip(),
                model=self.OPENROUTER_MODEL,
                api_key_env_var="OPENROUTER_API_KEY",
                priority=self.OPENROUTER_PRIORITY,
                enabled=self.OPENROUTER_ENABLED,
                configured_max_tokens=self.OPENROUTER_MAX_TOKENS,
                configured_effort=self.OPENROUTER_REASONING_EFFORT,
                docs_url="https://openrouter.ai/docs",
                rate_limit_note=":free models capped at 20 RPM and 50 (or 1000) RPD.",
            ),
            self._build_provider(
                name="mistral",
                provider_type="openai_compatible",
                base_url=self.MISTRAL_BASE_URL.strip(),
                model=self.MISTRAL_MODEL,
                api_key_env_var="MISTRAL_API_KEY",
                priority=self.MISTRAL_PRIORITY,
                enabled=self.MISTRAL_ENABLED,
                configured_max_tokens=self.MISTRAL_MAX_TOKENS,
                configured_effort=self.MISTRAL_REASONING_EFFORT,
                docs_url="https://docs.mistral.ai/resources/known-limitations/",
                rate_limit_note="Per-org RPS/RPM/TPM; check Mistral Studio Admin Panel.",
            ),
            self._build_provider(
                name="huggingface",
                provider_type="openai_compatible",
                base_url=self.HF_BASE_URL.strip(),
                model=self.HF_MODEL,
                api_key_env_var="HF_TOKEN",
                priority=self.HF_PRIORITY,
                enabled=self.HF_ENABLED,
                configured_max_tokens=self.HF_MAX_TOKENS,
                configured_effort=self.HF_REASONING_EFFORT,
                docs_url="https://huggingface.co/docs/inference-providers",
                rate_limit_note="Free accounts lack monthly credits; promo/funded only.",
            ),
            self._build_provider(
                name="github_models",
                provider_type="openai_compatible",
                base_url=self.GITHUB_BASE_URL.strip(),
                model=self.GITHUB_MODEL,
                api_key_env_var="GITHUB_TOKEN",
                priority=self.GITHUB_PRIORITY,
                enabled=self.GITHUB_ENABLED,
                configured_max_tokens=self.GITHUB_MAX_TOKENS,
                configured_effort=self.GITHUB_REASONING_EFFORT,
                docs_url="https://docs.github.com/en/github-models",
                rate_limit_note="retired July 30, 2026, catalog returns a static OK stub",
                retired=True,
            ),
        ]
        return sorted(providers, key=lambda item: item.priority)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings instance."""
    return Settings()
