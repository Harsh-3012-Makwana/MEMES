"""Application settings and multi-provider registry configuration."""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class ProviderConfig(BaseModel):
    """Configuration entry for a single LLM provider in the failover registry."""

    name: str
    provider_type: Literal["gemini", "openai_compatible"]
    base_url: str | None = None
    model: str = ""
    api_key_env_var: str
    priority: int = Field(ge=1)
    enabled: bool = False
    docs_url: str = ""
    rate_limit_note: str = ""


class Settings(BaseSettings):
    """Typed runtime settings loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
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
    MEMORYMESH_RUNS_DIR: str = "runs"
    MEMORYMESH_DAILY_LLM_CALL_CAP: int = Field(default=500, ge=1, le=100000)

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

    # Provider 2: Groq
    GROQ_API_KEY: SecretStr | None = None
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"
    GROQ_MODEL: str = ""
    GROQ_ENABLED: bool = False
    GROQ_PRIORITY: int = 2

    # Provider 3: Cerebras
    CEREBRAS_API_KEY: SecretStr | None = None
    CEREBRAS_BASE_URL: str = "https://api.cerebras.ai/v1"
    CEREBRAS_MODEL: str = ""
    CEREBRAS_ENABLED: bool = False
    CEREBRAS_PRIORITY: int = 3

    # Provider 4: NVIDIA NIM
    NVIDIA_API_KEY: SecretStr | None = None
    NVIDIA_BASE_URL: str = "https://integrate.api.nvidia.com/v1"
    NVIDIA_MODEL: str = ""
    NVIDIA_ENABLED: bool = False
    NVIDIA_PRIORITY: int = 4

    # Provider 5: OpenRouter (:free)
    OPENROUTER_API_KEY: SecretStr | None = None
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
    OPENROUTER_MODEL: str = ""
    OPENROUTER_ENABLED: bool = False
    OPENROUTER_PRIORITY: int = 5

    # Provider 6: Mistral AI
    MISTRAL_API_KEY: SecretStr | None = None
    MISTRAL_BASE_URL: str = "https://api.mistral.ai/v1"
    MISTRAL_MODEL: str = ""
    MISTRAL_ENABLED: bool = False
    MISTRAL_PRIORITY: int = 6

    # Provider 7: Hugging Face Router
    HF_TOKEN: SecretStr | None = None
    HF_BASE_URL: str = "https://router.huggingface.co/v1"
    HF_MODEL: str = ""
    HF_ENABLED: bool = False
    HF_PRIORITY: int = 7

    # Provider 8: GitHub Models
    GITHUB_TOKEN: SecretStr | None = None
    GITHUB_BASE_URL: str = "https://models.github.ai/inference"
    GITHUB_MODEL: str = ""
    GITHUB_ENABLED: bool = False
    GITHUB_PRIORITY: int = 8

    def get_secret_value(self, env_var: str) -> str | None:
        """Return raw API key value without logging or exposing `.env`."""
        field_val = getattr(self, env_var, None)
        if isinstance(field_val, SecretStr):
            raw = field_val.get_secret_value().strip()
            if raw:
                return raw
        env_raw = os.environ.get(env_var, "").strip()
        return env_raw or None

    def get_provider_registry(self) -> list[ProviderConfig]:
        """Return all configured candidate providers sorted by ascending priority."""
        providers = [
            ProviderConfig(
                name="gemini",
                provider_type="gemini",
                base_url=None,
                model=self.GEMINI_MODEL.strip(),
                api_key_env_var="GEMINI_API_KEY",
                priority=self.GEMINI_PRIORITY,
                enabled=self.GEMINI_ENABLED,
                docs_url="https://ai.google.dev/gemini-api/docs",
                rate_limit_note="Free tier per project; check AI Studio dashboard.",
            ),
            ProviderConfig(
                name="groq",
                provider_type="openai_compatible",
                base_url=self.GROQ_BASE_URL.strip(),
                model=self.GROQ_MODEL.strip(),
                api_key_env_var="GROQ_API_KEY",
                priority=self.GROQ_PRIORITY,
                enabled=self.GROQ_ENABLED,
                docs_url="https://console.groq.com/docs/rate-limits",
                rate_limit_note="Typically ~30 RPM / 1k-14.4k RPD depending on model.",
            ),
            ProviderConfig(
                name="cerebras",
                provider_type="openai_compatible",
                base_url=self.CEREBRAS_BASE_URL.strip(),
                model=self.CEREBRAS_MODEL.strip(),
                api_key_env_var="CEREBRAS_API_KEY",
                priority=self.CEREBRAS_PRIORITY,
                enabled=self.CEREBRAS_ENABLED,
                docs_url="https://cerebras-inference.mintlify.site/",
                rate_limit_note="Shared/trial tier typically ~5 RPM; avoid bulk evals.",
            ),
            ProviderConfig(
                name="nvidia_nim",
                provider_type="openai_compatible",
                base_url=self.NVIDIA_BASE_URL.strip(),
                model=self.NVIDIA_MODEL.strip(),
                api_key_env_var="NVIDIA_API_KEY",
                priority=self.NVIDIA_PRIORITY,
                enabled=self.NVIDIA_ENABLED,
                docs_url="https://docs.nvidia.com/nim/",
                rate_limit_note="Free developer sandbox; dynamic per-model RPM.",
            ),
            ProviderConfig(
                name="openrouter",
                provider_type="openai_compatible",
                base_url=self.OPENROUTER_BASE_URL.strip(),
                model=self.OPENROUTER_MODEL.strip(),
                api_key_env_var="OPENROUTER_API_KEY",
                priority=self.OPENROUTER_PRIORITY,
                enabled=self.OPENROUTER_ENABLED,
                docs_url="https://openrouter.ai/docs",
                rate_limit_note=":free models capped at 20 RPM and 50 (or 1000) RPD.",
            ),
            ProviderConfig(
                name="mistral",
                provider_type="openai_compatible",
                base_url=self.MISTRAL_BASE_URL.strip(),
                model=self.MISTRAL_MODEL.strip(),
                api_key_env_var="MISTRAL_API_KEY",
                priority=self.MISTRAL_PRIORITY,
                enabled=self.MISTRAL_ENABLED,
                docs_url="https://docs.mistral.ai/resources/known-limitations/",
                rate_limit_note="Per-org RPS/RPM/TPM; check Mistral Studio Admin Panel.",
            ),
            ProviderConfig(
                name="huggingface",
                provider_type="openai_compatible",
                base_url=self.HF_BASE_URL.strip(),
                model=self.HF_MODEL.strip(),
                api_key_env_var="HF_TOKEN",
                priority=self.HF_PRIORITY,
                enabled=self.HF_ENABLED,
                docs_url="https://huggingface.co/docs/inference-providers",
                rate_limit_note="Free accounts lack monthly credits; promo/funded only.",
            ),
            ProviderConfig(
                name="github_models",
                provider_type="openai_compatible",
                base_url=self.GITHUB_BASE_URL.strip(),
                model=self.GITHUB_MODEL.strip(),
                api_key_env_var="GITHUB_TOKEN",
                priority=self.GITHUB_PRIORITY,
                enabled=self.GITHUB_ENABLED,
                docs_url="https://docs.github.com/en/github-models",
                rate_limit_note="Strict UserByModelByDay & per-minute prototyping limits.",
            ),
        ]
        return sorted(providers, key=lambda item: item.priority)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings instance."""
    return Settings()
