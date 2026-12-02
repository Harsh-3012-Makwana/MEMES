"""Official google-genai SDK adapter for Gemini models."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx
from google import genai
from google.genai import errors, types

from memorymesh.config import ProviderConfig, ReasoningEffort
from memorymesh.llm.base import (
    AdapterResult,
    ProviderRequestError,
    parse_retry_after_seconds,
    redact_secret,
)


def _build_thinking_config(effort: ReasoningEffort | None) -> types.ThinkingConfig | None:
    if effort is None:
        return None
    mapping: dict[str, types.ThinkingLevel] = {
        "minimal": types.ThinkingLevel.MINIMAL,
        "low": types.ThinkingLevel.LOW,
        "medium": types.ThinkingLevel.MEDIUM,
        "high": types.ThinkingLevel.HIGH,
    }
    if effort in mapping:
        return types.ThinkingConfig(thinking_level=mapping[effort])
    if effort == "none":
        return types.ThinkingConfig(thinking_budget=0)
    return None


def _has_max_tokens_finish_reason(response: Any) -> bool:
    candidates = getattr(response, "candidates", None)
    if not candidates:
        return False
    for cand in candidates:
        reason = getattr(cand, "finish_reason", None)
        if reason is None:
            continue
        if reason == types.FinishReason.MAX_TOKENS or str(reason).endswith("MAX_TOKENS"):
            return True
    return False


def _split_messages(messages: list[dict[str, str]]) -> tuple[str | None, list[types.Content]]:
    system_parts: list[str] = []
    contents: list[types.Content] = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "system":
            system_parts.append(content)
        else:
            gemini_role = "model" if role == "assistant" else "user"
            contents.append(types.Content(role=gemini_role, parts=[types.Part(text=content)]))
    system_instruction = "\n\n".join(system_parts) if system_parts else None
    return system_instruction, contents


def _extract_gemini_usage(response: Any) -> dict[str, int]:
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return {}
    out: dict[str, int] = {}
    prompt_cnt = getattr(usage, "prompt_token_count", None)
    cand_cnt = getattr(usage, "candidates_token_count", None)
    total_cnt = getattr(usage, "total_token_count", None)
    if isinstance(prompt_cnt, int):
        out["input_tokens"] = prompt_cnt
    if isinstance(cand_cnt, int):
        out["output_tokens"] = cand_cnt
    if isinstance(total_cnt, int):
        out["total_tokens"] = total_cnt
    elif "input_tokens" in out and "output_tokens" in out:
        out["total_tokens"] = out["input_tokens"] + out["output_tokens"]
    return out


def _extract_retry_after_from_api_error(exc: errors.APIError) -> float | None:
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    return parse_retry_after_seconds(raw if isinstance(raw, str) else None)


class GeminiAdapter:
    """Adapter calling Gemini via `google-genai` with strict timeout & single-attempt mode."""

    def __init__(self, *, client_factory: Callable[[str], Any] | None = None) -> None:
        self._client_factory = client_factory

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
        """Generate a single JSON response from Gemini."""
        system_instruction, contents = _split_messages(messages)
        timeout_ms = max(1000, int(timeout_seconds * 1000))
        thinking_cfg = _build_thinking_config(provider.reasoning_effort)

        def _make_config(tc: types.ThinkingConfig | None) -> types.GenerateContentConfig:
            kwargs: dict[str, Any] = {
                "system_instruction": system_instruction,
                "temperature": temperature,
                "max_output_tokens": max_tokens,
                "response_mime_type": "application/json",
                "http_options": types.HttpOptions(
                    timeout=timeout_ms,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            }
            if tc is not None:
                kwargs["thinking_config"] = tc
            return types.GenerateContentConfig(**kwargs)

        client = (
            self._client_factory(api_key)
            if self._client_factory is not None
            else genai.Client(api_key=api_key)
        )

        t0 = time.perf_counter_ns()
        try:
            try:
                response = client.models.generate_content(
                    model=provider.model,
                    contents=contents,
                    config=_make_config(thinking_cfg),
                )
            except errors.APIError as first_exc:
                if getattr(first_exc, "code", None) == 400 and thinking_cfg is not None:
                    response = client.models.generate_content(
                        model=provider.model,
                        contents=contents,
                        config=_make_config(None),
                    )
                else:
                    raise
        except errors.APIError as exc:
            code = getattr(exc, "code", None)
            retry_after = _extract_retry_after_from_api_error(exc)
            if code == 429:
                raise ProviderRequestError(
                    provider_name=provider.name,
                    error_kind="rate_limit",
                    status_code=429,
                    retry_after_seconds=retry_after,
                    safe_message=f"{provider.name} rate limited (HTTP 429).",
                ) from exc
            if code in (401, 403):
                raise ProviderRequestError(
                    provider_name=provider.name,
                    error_kind="auth_error",
                    status_code=code,
                    safe_message=f"{provider.name} authentication rejected (HTTP {code}).",
                ) from exc
            if code in (408, 504):
                raise ProviderRequestError(
                    provider_name=provider.name,
                    error_kind="timeout",
                    status_code=code,
                    retry_after_seconds=retry_after,
                    safe_message=f"{provider.name} timed out (HTTP {code}).",
                ) from exc
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="http_error",
                status_code=code if isinstance(code, int) else None,
                retry_after_seconds=retry_after,
                safe_message=f"{provider.name} APIError (code={code}).",
            ) from exc
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="timeout",
                safe_message=f"{provider.name} request timed out.",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            safe = redact_secret(f"{provider.name} error: {type(exc).__name__}", api_key)
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="network_error",
                safe_message=safe,
            ) from exc

        latency_ms = max(0, int((time.perf_counter_ns() - t0) / 1_000_000))
        if _has_max_tokens_finish_reason(response):
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="truncated",
                safe_message=f"{provider.name} truncated output (finish_reason=MAX_TOKENS).",
            )

        raw_text = getattr(response, "text", None) or ""
        if not raw_text.strip():
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="truncated",
                safe_message=f"{provider.name} returned empty reply (treated as truncated).",
            )

        return AdapterResult(
            raw_text=raw_text,
            token_usage=_extract_gemini_usage(response),
            latency_ms=latency_ms,
        )
