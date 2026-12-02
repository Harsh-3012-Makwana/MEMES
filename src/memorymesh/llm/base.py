"""Shared LLM adapter result, error types, Retry-After parser, and JSON fence stripping."""

from __future__ import annotations

import email.utils
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from memorymesh.config import ProviderConfig

ErrorKind = Literal[
    "rate_limit",
    "timeout",
    "truncated",
    "auth_error",
    "http_error",
    "network_error",
    "empty_response",
]


@dataclass(frozen=True)
class AdapterResult:
    """Raw completion returned by a single provider adapter call."""

    raw_text: str
    token_usage: dict[str, int]
    latency_ms: int


class ProviderRequestError(RuntimeError):
    """Sanitized failure raised by an LLM provider adapter (never holds secrets)."""

    def __init__(
        self,
        *,
        provider_name: str,
        error_kind: ErrorKind,
        safe_message: str,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(safe_message)
        self.provider_name = provider_name
        self.error_kind = error_kind
        self.safe_message = safe_message
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class ProviderAdapter(Protocol):
    """Unified interface for Gemini and OpenAI-compatible provider clients."""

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
        """Execute one completion request and return raw text + usage metadata."""
        ...


def parse_retry_after_seconds(header_value: str | None) -> float | None:
    """Parse HTTP Retry-After header (numeric seconds or RFC 7231 HTTP-date)."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        return max(0.0, min(secs, 3600.0))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return max(0.0, min(delta, 3600.0))
    except (TypeError, ValueError):
        return None


def strip_json_fences(raw_text: str) -> str:
    """Strip surrounding Markdown code fences if a provider wrapped JSON in ```json."""
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return text


def redact_secret(text: str, secret: str | None) -> str:
    """Ensure a secret key value never leaks into stored logs or error strings."""
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")
