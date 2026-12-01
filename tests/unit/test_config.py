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
