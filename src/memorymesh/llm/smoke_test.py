"""Single-call smoke test across enabled LLM providers verifying JSON `{"ok": true}`."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass

from memorymesh.config import ProviderConfig, Settings, get_settings
from memorymesh.llm.base import ProviderAdapter, ProviderRequestError, strip_json_fences
from memorymesh.llm.gemini_adapter import GeminiAdapter
from memorymesh.llm.openai_compat import OpenAICompatClient

_SMOKE_MESSAGES: list[dict[str, str]] = [
    {"role": "system", "content": "Output valid JSON only."},
    {"role": "user", "content": 'Return strictly this JSON object: {"ok": true}'},
]


@dataclass(frozen=True)
class SmokeTestResult:
    """Sanitized single-provider smoke test outcome (never holds secrets or bodies)."""

    provider: str
    model: str
    passed: bool
    error_kind: str | None = None
    latency_ms: int | None = None


def _classify_provider_error(exc: ProviderRequestError) -> str:
    """Map ProviderRequestError cleanly to 401/402/403/429/timeout/truncated/empty."""
    if exc.status_code in (401, 402, 403, 429):
        return str(exc.status_code)
    if exc.error_kind == "timeout":
        return "timeout"
    msg_lower = exc.safe_message.lower()
    if (
        exc.error_kind == "empty_response"
        or "empty reply" in msg_lower
        or "empty message" in msg_lower
    ):
        return "empty"
    if exc.error_kind == "truncated":
        return "truncated"
    if exc.status_code is not None:
        return f"http_{exc.status_code}"
    return exc.error_kind


def smoke_test_provider(
    provider: ProviderConfig,
    settings: Settings,
    *,
    gemini_adapter: ProviderAdapter | None = None,
    openai_adapter: ProviderAdapter | None = None,
) -> SmokeTestResult:
    """Execute one minimal JSON health request against `provider`."""
    if provider.retired:
        return SmokeTestResult(
            provider=provider.name,
            model=provider.model.strip() or "unset",
            passed=False,
            error_kind="retired",
            latency_ms=None,
        )

    if not provider.model.strip():
        return SmokeTestResult(
            provider=provider.name,
            model="unset",
            passed=False,
            error_kind="unset_model",
            latency_ms=None,
        )

    api_key = settings.get_secret_value(provider.api_key_env_var)
    if api_key is None:
        return SmokeTestResult(
            provider=provider.name,
            model=provider.model,
            passed=False,
            error_kind="missing_key",
            latency_ms=None,
        )

    adapter: ProviderAdapter = (
        gemini_adapter or GeminiAdapter()
        if provider.provider_type == "gemini"
        else openai_adapter or OpenAICompatClient()
    )

    try:
        res = adapter.complete(
            provider=provider,
            api_key=api_key,
            messages=_SMOKE_MESSAGES,
            temperature=settings.MEMORYMESH_LLM_TEMPERATURE,
            max_tokens=provider.max_tokens,
            timeout_seconds=settings.MEMORYMESH_DEFAULT_TIMEOUT_SECONDS,
        )
    except ProviderRequestError as exc:
        return SmokeTestResult(
            provider=provider.name,
            model=provider.model,
            passed=False,
            error_kind=_classify_provider_error(exc),
            latency_ms=None,
        )

    cleaned = strip_json_fences(res.raw_text)
    if not cleaned:
        return SmokeTestResult(
            provider=provider.name,
            model=provider.model,
            passed=False,
            error_kind="empty",
            latency_ms=None,
        )

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return SmokeTestResult(
            provider=provider.name,
            model=provider.model,
            passed=False,
            error_kind="bad_json",
            latency_ms=None,
        )

    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        return SmokeTestResult(
            provider=provider.name,
            model=provider.model,
            passed=False,
            error_kind="bad_json",
            latency_ms=None,
        )

    return SmokeTestResult(
        provider=provider.name,
        model=provider.model,
        passed=True,
        error_kind=None,
        latency_ms=res.latency_ms,
    )


def run_smoke_tests(
    settings: Settings | None = None,
    *,
    providers: list[str] | None = None,
    gemini_adapter: ProviderAdapter | None = None,
    openai_adapter: ProviderAdapter | None = None,
) -> list[SmokeTestResult]:
    """Run one smoke call per enabled provider with a configured model (priority order)."""
    resolved = settings or get_settings()
    registry = resolved.get_provider_registry()
    if providers is not None:
        wanted = set(providers)
        targets = [p for p in registry if p.name in wanted]
    else:
        targets = [p for p in registry if not p.retired and p.enabled and bool(p.model.strip())]

    return [
        smoke_test_provider(
            cfg,
            resolved,
            gemini_adapter=gemini_adapter,
            openai_adapter=openai_adapter,
        )
        for cfg in targets
    ]


def format_smoke_report(results: list[SmokeTestResult]) -> str:
    """Format sanitized table of provider, model, pass/fail, error kind, and latency."""
    lines = ["LLM Smoke Test Report:"]
    for item in results:
        status_str = "PASS" if item.passed else "FAIL"
        err_str = item.error_kind or "-"
        lat_str = f"{item.latency_ms}ms" if item.passed and item.latency_ms is not None else "-"
        lines.append(
            f"- {item.provider} | model={item.model} | status={status_str} "
            f"| error={err_str} | latency={lat_str}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `python -m memorymesh.llm.smoke_test`."""
    parser = argparse.ArgumentParser(description="Run single-call JSON smoke test per provider.")
    parser.add_argument(
        "--providers",
        default=None,
        help="Optional comma-separated provider names to test.",
    )
    args = parser.parse_args(argv)
    provider_list = (
        [p.strip() for p in args.providers.split(",") if p.strip()] if args.providers else None
    )
    results = run_smoke_tests(providers=provider_list)
    print(format_smoke_report(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
