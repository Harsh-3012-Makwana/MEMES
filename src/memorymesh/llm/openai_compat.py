"""Generic OpenAI-compatible HTTP client via httpx for free-tier LLM providers."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from memorymesh.config import ProviderConfig
from memorymesh.llm.base import (
    AdapterResult,
    ProviderRequestError,
    parse_retry_after_seconds,
    redact_secret,
)


def _extract_content_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def _extract_token_usage(payload: dict[str, Any]) -> dict[str, int]:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return {}
    out: dict[str, int] = {}
    if isinstance(usage.get("prompt_tokens"), int):
        out["input_tokens"] = usage["prompt_tokens"]
    if isinstance(usage.get("completion_tokens"), int):
        out["output_tokens"] = usage["completion_tokens"]
    if isinstance(usage.get("total_tokens"), int):
        out["total_tokens"] = usage["total_tokens"]
    elif "input_tokens" in out and "output_tokens" in out:
        out["total_tokens"] = out["input_tokens"] + out["output_tokens"]
    return out


class OpenAICompatClient:
    """Reusable OpenAI `/chat/completions` HTTP adapter backed by `httpx`."""

    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    def complete(
        self,
        *,
        provider: ProviderConfig,
        api_key: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        timeout_seconds: float,
    ) -> AdapterResult:
        """Send a single chat-completion request with JSON mode fallback if needed."""
        if not provider.base_url:
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="http_error",
                safe_message=f"Provider '{provider.name}' is missing base_url.",
            )

        url = f"{provider.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body: dict[str, Any] = {
            "model": provider.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }

        t0 = time.perf_counter_ns()
        response = self._send_with_json_mode_fallback(
            provider_name=provider.name,
            api_key=api_key,
            url=url,
            headers=headers,
            body=body,
            timeout_seconds=timeout_seconds,
        )
        latency_ms = max(0, int((time.perf_counter_ns() - t0) / 1_000_000))

        retry_after = parse_retry_after_seconds(response.headers.get("Retry-After"))
        if response.status_code == 429:
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="rate_limit",
                status_code=429,
                retry_after_seconds=retry_after,
                safe_message=f"{provider.name} rate limited (HTTP 429).",
            )
        if response.status_code in (401, 403):
            code = response.status_code
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="auth_error",
                status_code=code,
                safe_message=f"{provider.name} authentication rejected (HTTP {code}).",
            )
        if response.status_code in (408, 504):
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="timeout",
                status_code=response.status_code,
                retry_after_seconds=retry_after,
                safe_message=f"{provider.name} request timed out (HTTP {response.status_code}).",
            )
        if response.status_code >= 400:
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="http_error",
                status_code=response.status_code,
                retry_after_seconds=retry_after,
                safe_message=f"{provider.name} returned HTTP {response.status_code}.",
            )

        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="empty_response",
                safe_message=f"{provider.name} returned non-JSON HTTP body.",
            ) from exc

        if not isinstance(payload, dict):
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="empty_response",
                safe_message=f"{provider.name} returned unexpected JSON root type.",
            )

        raw_text = _extract_content_text(payload)
        if not raw_text.strip():
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="empty_response",
                safe_message=f"{provider.name} returned empty message content.",
            )

        return AdapterResult(
            raw_text=raw_text,
            token_usage=_extract_token_usage(payload),
            latency_ms=latency_ms,
        )

    def _send_with_json_mode_fallback(
        self,
        *,
        provider_name: str,
        api_key: str,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        timeout_seconds: float,
    ) -> httpx.Response:
        client_kwargs: dict[str, Any] = {"timeout": timeout_seconds}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        with httpx.Client(**client_kwargs) as client:
            try:
                response = client.post(url, headers=headers, json=body)
            except httpx.TimeoutException as exc:
                raise ProviderRequestError(
                    provider_name=provider_name,
                    error_kind="timeout",
                    safe_message=f"{provider_name} HTTP request timed out.",
                ) from exc
            except httpx.HTTPError as exc:
                msg = redact_secret(f"{provider_name} network error: {type(exc).__name__}", api_key)
                raise ProviderRequestError(
                    provider_name=provider_name,
                    error_kind="network_error",
                    safe_message=msg,
                ) from exc

            # Some OpenAI-compatible models reject response_format={"type": "json_object"}
            if response.status_code == 400 and "response_format" in response.text.lower():
                fallback_body = {k: v for k, v in body.items() if k != "response_format"}
                try:
                    response = client.post(url, headers=headers, json=fallback_body)
                except httpx.TimeoutException as exc:
                    raise ProviderRequestError(
                        provider_name=provider_name,
                        error_kind="timeout",
                        safe_message=f"{provider_name} HTTP request timed out.",
                    ) from exc
                except httpx.HTTPError as exc:
                    msg = redact_secret(
                        f"{provider_name} network error: {type(exc).__name__}", api_key
                    )
                    raise ProviderRequestError(
                        provider_name=provider_name,
                        error_kind="network_error",
                        safe_message=msg,
                    ) from exc

        return response
