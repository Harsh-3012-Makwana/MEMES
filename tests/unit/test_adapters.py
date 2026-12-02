"""Unit tests for OpenAICompatClient and GeminiAdapter using fake transports/clients."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from google.genai import errors

from memorymesh.config import ProviderConfig
from memorymesh.llm.base import ProviderRequestError, parse_retry_after_seconds
from memorymesh.llm.gemini_adapter import GeminiAdapter
from memorymesh.llm.openai_compat import OpenAICompatClient


def _openai_provider(name: str = "groq", model: str = "fake-llama") -> ProviderConfig:
    return ProviderConfig(
        name=name,
        provider_type="openai_compatible",
        base_url="https://example.invalid/v1",
        model=model,
        api_key_env_var="GROQ_API_KEY",
        priority=2,
        enabled=True,
    )


def _gemini_provider(model: str = "fake-gemini") -> ProviderConfig:
    return ProviderConfig(
        name="gemini",
        provider_type="gemini",
        base_url=None,
        model=model,
        api_key_env_var="GEMINI_API_KEY",
        priority=1,
        enabled=True,
    )


def test_parse_retry_after_seconds() -> None:
    """Retry-After parses numeric seconds and rejects invalid headers safely."""
    assert parse_retry_after_seconds("45") == 45.0
    assert parse_retry_after_seconds("99999") == 3600.0
    assert parse_retry_after_seconds("not-a-date") is None
    assert parse_retry_after_seconds(None) is None


def test_openai_compat_success_and_response_format_fallback() -> None:
    """OpenAI-compat sends temperature=0, max_tokens, and retries without response_format."""
    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        if "response_format" in body:
            return httpx.Response(status_code=400, text="Unsupported parameter: response_format")
        return httpx.Response(
            status_code=200,
            json={
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15},
            },
        )

    client = OpenAICompatClient(transport=httpx.MockTransport(handler))
    res = client.complete(
        provider=_openai_provider(),
        api_key="super-secret-groq-key",
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
        temperature=0.0,
        max_tokens=256,
        timeout_seconds=10.0,
    )
    assert res.raw_text == '{"ok": true}'
    assert res.token_usage == {"input_tokens": 11, "output_tokens": 4, "total_tokens": 15}
    assert len(seen_bodies) == 2
    assert seen_bodies[0]["temperature"] == 0.0
    assert seen_bodies[0]["max_tokens"] == 256
    assert "response_format" not in seen_bodies[1]


def test_openai_compat_429_retry_after_timeout_and_secret_redaction() -> None:
    """OpenAI-compat maps 429 Retry-After, timeout, and network errors without leaking keys."""
    rate_transport = httpx.MockTransport(
        lambda req: httpx.Response(status_code=429, headers={"Retry-After": "90"}, text="slow down")
    )
    with pytest.raises(ProviderRequestError) as exc_429:
        OpenAICompatClient(transport=rate_transport).complete(
            provider=_openai_provider(),
            api_key="secret-key-xyz",
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.0,
            max_tokens=128,
            timeout_seconds=5.0,
        )
    assert exc_429.value.error_kind == "rate_limit"
    assert exc_429.value.retry_after_seconds == 90.0
    assert "secret-key-xyz" not in exc_429.value.safe_message

    def timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=req)

    with pytest.raises(ProviderRequestError) as exc_to:
        OpenAICompatClient(transport=httpx.MockTransport(timeout_handler)).complete(
            provider=_openai_provider(),
            api_key="secret-key-xyz",
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.0,
            max_tokens=128,
            timeout_seconds=5.0,
        )
    assert exc_to.value.error_kind == "timeout"


def test_gemini_adapter_success_timeout_and_429_retry_after() -> None:
    """GeminiAdapter sets config fields, extracts usage, and maps 429/timeout safely."""
    captured: dict[str, Any] = {}

    class FakeModels:
        def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
            captured["model"] = model
            captured["contents"] = contents
            captured["config"] = config
            return SimpleNamespace(
                text='{"ok": true}',
                usage_metadata=SimpleNamespace(
                    prompt_token_count=20,
                    candidates_token_count=7,
                    total_token_count=27,
                ),
            )

    adapter = GeminiAdapter(client_factory=lambda key: SimpleNamespace(models=FakeModels()))
    res = adapter.complete(
        provider=_gemini_provider(),
        api_key="secret-gem",
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}],
        temperature=0.0,
        max_tokens=512,
        timeout_seconds=12.0,
    )
    assert res.raw_text == '{"ok": true}'
    assert res.token_usage == {"input_tokens": 20, "output_tokens": 7, "total_tokens": 27}
    assert captured["config"].temperature == 0.0
    assert captured["config"].max_output_tokens == 512
    assert captured["config"].http_options.timeout == 12000
    assert captured["config"].http_options.retry_options.attempts == 1

    class FakeRateLimitModels:
        def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
            del model, contents, config
            fake_resp = httpx.Response(status_code=429, headers={"Retry-After": "75"})
            raise errors.APIError(429, {"error": {"message": "quota"}}, fake_resp)

    rate_adapter = GeminiAdapter(
        client_factory=lambda key: SimpleNamespace(models=FakeRateLimitModels())
    )
    with pytest.raises(ProviderRequestError) as exc_429:
        rate_adapter.complete(
            provider=_gemini_provider(),
            api_key="secret-gem",
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.0,
            max_tokens=128,
            timeout_seconds=5.0,
        )
    assert exc_429.value.error_kind == "rate_limit"
    assert exc_429.value.retry_after_seconds == 75.0


def test_adapters_handle_reasoning_effort_and_truncated_or_empty_replies() -> None:
    """finish_reason=length / MAX_TOKENS and empty replies raise error_kind='truncated'."""
    seen_or_bodies: list[dict[str, Any]] = []

    def or_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_or_bodies.append(body)
        return httpx.Response(
            status_code=200,
            json={"choices": [{"finish_reason": "length", "message": {"content": '{"partial":'}}]},
        )

    or_prov = ProviderConfig(
        name="openrouter",
        provider_type="openai_compatible",
        base_url="https://example.invalid/v1",
        model="google/gemma-4-31b-it:free",
        api_key_env_var="OPENROUTER_API_KEY",
        priority=5,
        enabled=True,
        max_tokens=1500,
        reasoning_effort="low",
    )
    with pytest.raises(ProviderRequestError) as exc_len:
        OpenAICompatClient(transport=httpx.MockTransport(or_handler)).complete(
            provider=or_prov,
            api_key="fake-or",
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.0,
            max_tokens=1500,
            timeout_seconds=10.0,
        )
    assert exc_len.value.error_kind == "truncated"
    assert seen_or_bodies[0]["reasoning"] == {"effort": "low"}

    empty_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            status_code=200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "   "}}]},
        )
    )
    groq_prov = _openai_provider().model_copy(update={"reasoning_effort": "low"})
    with pytest.raises(ProviderRequestError) as exc_empty:
        OpenAICompatClient(transport=empty_transport).complete(
            provider=groq_prov,
            api_key="fake-groq",
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.0,
            max_tokens=1500,
            timeout_seconds=10.0,
        )
    assert exc_empty.value.error_kind == "truncated"

    gem_captured: dict[str, Any] = {}

    class FakeTruncModels:
        def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
            del model, contents
            gem_captured["config"] = config
            return SimpleNamespace(
                text='{"partial":',
                candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")],
                usage_metadata=None,
            )

    gem_prov = _gemini_provider("gemini-3.5-flash").model_copy(
        update={"max_tokens": 1500, "reasoning_effort": "low"}
    )
    with pytest.raises(ProviderRequestError) as exc_gem:
        GeminiAdapter(
            client_factory=lambda key: SimpleNamespace(models=FakeTruncModels())
        ).complete(
            provider=gem_prov,
            api_key="fake-gem",
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.0,
            max_tokens=1500,
            timeout_seconds=10.0,
        )
    assert exc_gem.value.error_kind == "truncated"
    assert gem_captured["config"].thinking_config is not None
