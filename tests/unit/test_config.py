"""Unit tests for Step 1A config loading and provider verification formatting."""

from __future__ import annotations

import httpx

from memorymesh.config import ProviderConfig, Settings
from memorymesh.llm.verify_providers import (
    ProviderVerificationResult,
    _extract_model_ids,
    _list_openai_compat_models,
    format_verification_report,
    verify_provider,
)


def test_settings_masks_secrets_and_sorts_registry() -> None:
    """API keys must use SecretStr and registry must sort ascending by priority."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        GEMINI_API_KEY="fake-secret-gemini-key",
        GEMINI_PRIORITY=5,
        GROQ_PRIORITY=1,
    )
    assert "fake-secret-gemini-key" not in repr(settings)
    assert settings.get_secret_value("GEMINI_API_KEY") == "fake-secret-gemini-key"
    assert settings.get_secret_value("GROQ_API_KEY") is None

    registry = settings.get_provider_registry()
    priorities = [p.priority for p in registry]
    assert priorities == sorted(priorities)
    assert registry[0].name == "groq"


def test_verify_provider_skips_missing_key() -> None:
    """Missing keys should report key_present=False and SKIPPED without failing."""
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    groq_cfg = next(p for p in settings.get_provider_registry() if p.name == "groq")
    res = verify_provider(groq_cfg, settings)
    assert res.key_present is False
    assert res.status == "SKIPPED"
    assert res.models == []


def test_extract_model_ids_and_report_never_include_secrets() -> None:
    """Report formatting outputs only provider name, key flag, status, and model IDs."""
    payload = {"data": [{"id": "model-b"}, {"id": "model-a"}, {"id": "model-b"}]}
    assert _extract_model_ids(payload) == ["model-a", "model-b"]

    report = format_verification_report(
        [
            ProviderVerificationResult(
                provider="groq",
                key_present=True,
                status="OK",
                models=["model-a", "model-b"],
            ),
            ProviderVerificationResult(
                provider="cerebras",
                key_present=False,
                status="SKIPPED",
                models=[],
                error_detail="key absent",
            ),
        ]
    )
    assert "groq | key=present | status=OK | models_count=2" in report
    assert "cerebras | key=absent | status=SKIPPED (key absent)" in report
    assert "* model-a" in report


def test_list_openai_compat_models_handles_invalid_json(monkeypatch: object) -> None:
    """Invalid JSON from /models should return a clean ERROR status."""
    provider = ProviderConfig(
        name="custom",
        provider_type="openai_compatible",
        base_url="https://example.invalid/v1",
        api_key_env_var="GROQ_API_KEY",
        priority=1,
    )

    transport = httpx.MockTransport(
        lambda request: httpx.Response(status_code=200, text="not-json")
    )
    orig_client = httpx.Client

    class PatchedClient(httpx.Client):
        def __init__(self, *args: object, **kwargs: object) -> None:
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    assert hasattr(monkeypatch, "setattr")
    monkeypatch.setattr(httpx, "Client", PatchedClient)  # type: ignore[attr-defined]
    try:
        status, models, err = _list_openai_compat_models(provider, "fake-key", 5.0)
    finally:
        monkeypatch.setattr(httpx, "Client", orig_client)  # type: ignore[attr-defined]

    assert status == "ERROR"
    assert models == []
    assert err == "Invalid JSON from /models"


def test_per_provider_max_tokens_and_reasoning_effort_defaults() -> None:
    """Reasoning models get 1500+low defaults unless overridden; Mistral Small gets none+512."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        GROQ_MODEL="openai/gpt-oss-120b",
        GEMINI_MODEL="gemini-3.5-flash",
        MISTRAL_MODEL="mistral-small-2603",
        OPENROUTER_MODEL="google/gemma-4-31b-it:free",
        CEREBRAS_MODEL="llama3.3-70b",
        GITHUB_MAX_TOKENS=768,
        GITHUB_MODEL="gpt-4o-mini",
    )
    by_name = {p.name: p for p in settings.get_provider_registry()}
    assert by_name["groq"].max_tokens == 1500
    assert by_name["groq"].reasoning_effort == "low"
    assert by_name["gemini"].max_tokens == 1500
    assert by_name["gemini"].reasoning_effort == "low"
    assert by_name["openrouter"].max_tokens == 1500
    assert by_name["openrouter"].reasoning_effort == "low"
    assert by_name["mistral"].max_tokens == 512
    assert by_name["mistral"].reasoning_effort == "none"
    assert by_name["cerebras"].max_tokens == 512
    assert by_name["cerebras"].reasoning_effort is None
    assert by_name["github_models"].max_tokens == 768
    assert settings.MEMORYMESH_EXTRACT_PROMPT_NAME == "extract_v1"
    assert settings.MEMORYMESH_DECIDE_PROMPT_NAME == "decide_v2"


def test_verify_report_caps_at_40_and_github_stub_diagnosis(monkeypatch: object) -> None:
    """Default verification output caps at 40 models and diagnoses retired GitHub stub."""
    models_55 = [f"m_{i:02d}" for i in range(55)]
    rep_capped = format_verification_report(
        [
            ProviderVerificationResult(
                provider="openrouter",
                key_present=True,
                status="OK",
                models=models_55,
            )
        ],
        limit_per_provider=40,
    )
    assert "models_count=55" in rep_capped
    assert "* m_39" in rep_capped
    assert "* m_40" not in rep_capped
    assert "15 more; pass --provider openrouter for full list" in rep_capped

    rep_full = format_verification_report(
        [
            ProviderVerificationResult(
                provider="openrouter",
                key_present=True,
                status="OK",
                models=models_55,
            )
        ],
        limit_per_provider=None,
    )
    assert "* m_54" in rep_full

    gh = ProviderConfig(
        name="github_models",
        provider_type="openai_compatible",
        base_url="https://models.github.ai/inference",
        api_key_env_var="GITHUB_TOKEN",
        priority=5,
    )
    transport = httpx.MockTransport(lambda req: httpx.Response(status_code=200, text="OK\r\n"))
    orig_client = httpx.Client

    class PatchedClient(httpx.Client):
        def __init__(self, *args: object, **kwargs: object) -> None:
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    assert hasattr(monkeypatch, "setattr")
    monkeypatch.setattr(httpx, "Client", PatchedClient)  # type: ignore[attr-defined]
    try:
        st, mods, err = _list_openai_compat_models(gh, "fake-gh-pat", 5.0)
    finally:
        monkeypatch.setattr(httpx, "Client", orig_client)  # type: ignore[attr-defined]
    assert st == "ERROR"
    assert mods == []
    assert err is not None and "retired" in err.lower()


def test_github_models_retired_and_excluded_from_failover() -> None:
    """github_models must remain retired, disabled, and excluded from LLMGateway failover."""
    from memorymesh.llm.gateway import LLMGateway

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        GITHUB_TOKEN="ghp-fake",
        GITHUB_MODEL="gpt-4o-mini",
        GITHUB_ENABLED=True,
        GROQ_API_KEY="gsk-fake",
        GROQ_MODEL="openai/gpt-oss-120b",
        GROQ_ENABLED=True,
    )
    by_name = {p.name: p for p in settings.get_provider_registry()}
    gh = by_name["github_models"]
    assert gh.retired is True
    assert gh.enabled is False
    assert "retired july 30, 2026" in gh.rate_limit_note.lower()

    gateway = LLMGateway(settings=settings)
    candidates = gateway._get_candidate_providers()
    assert [cfg.name for cfg, _ in candidates] == ["groq"]


def test_nvidia_nim_excluded_from_default_failover_unless_opted_in() -> None:
    """nvidia_nim skips default failover unless opted in or preferred explicitly."""
    from memorymesh.llm.gateway import LLMGateway

    base_kwargs = {
        "_env_file": None,
        "GROQ_API_KEY": "gsk-fake",
        "GROQ_MODEL": "openai/gpt-oss-120b",
        "GROQ_ENABLED": True,
        "GROQ_PRIORITY": 1,
        "NVIDIA_API_KEY": "nvapi-fake",
        "NVIDIA_MODEL": "nvidia/nemotron-3.5-lightning-30b-a3b",
        "NVIDIA_ENABLED": True,
        "NVIDIA_PRIORITY": 2,
        "GEMINI_API_KEY": "gem-fake",
        "GEMINI_MODEL": "gemini-3.5-flash-lite",
        "GEMINI_ENABLED": True,
        "GEMINI_PRIORITY": 3,
    }
    default_gw = LLMGateway(settings=Settings(**base_kwargs))  # type: ignore[arg-type]
    assert [cfg.name for cfg, _ in default_gw._get_candidate_providers()] == ["groq", "gemini"]

    explicit_gw = LLMGateway(
        settings=Settings(**base_kwargs),  # type: ignore[arg-type]
        preferred_provider="nvidia_nim",
        allow_failover=False,
    )
    assert [cfg.name for cfg, _ in explicit_gw._get_candidate_providers()] == ["nvidia_nim"]

    opt_in_gw = LLMGateway(
        settings=Settings(**base_kwargs, NVIDIA_ALLOW_IN_FAILOVER=True)  # type: ignore[arg-type]
    )
    assert [cfg.name for cfg, _ in opt_in_gw._get_candidate_providers()] == [
        "groq",
        "nvidia_nim",
        "gemini",
    ]
