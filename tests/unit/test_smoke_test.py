"""Unit tests for `memorymesh.llm.smoke_test` sanitization and error classification."""

from __future__ import annotations

from memorymesh.config import ProviderConfig, Settings
from memorymesh.llm.base import AdapterResult, ProviderRequestError
from memorymesh.llm.smoke_test import format_smoke_report, run_smoke_tests


class _MockSmokeAdapter:
    def __init__(self, behaviors: dict[str, AdapterResult | ProviderRequestError]) -> None:
        self._behaviors = behaviors
        self.seen_max_tokens: dict[str, int] = {}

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
        del api_key, messages, temperature, timeout_seconds
        self.seen_max_tokens[provider.name] = max_tokens
        outcome = self._behaviors[provider.name]
        if isinstance(outcome, ProviderRequestError):
            raise outcome
        return outcome


def test_smoke_test_reports_pass_fail_error_kinds_and_never_leaks_keys() -> None:
    """Each enabled model-set provider sends 1 call and reports sanitized error kinds."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        GROQ_API_KEY="secret-groq-do-not-print",
        GROQ_MODEL="openai/gpt-oss-120b",
        GROQ_ENABLED=True,
        GROQ_PRIORITY=1,
        GEMINI_API_KEY="secret-gem-do-not-print",
        GEMINI_MODEL="gemini-3.5-flash-lite",
        GEMINI_ENABLED=True,
        GEMINI_PRIORITY=2,
        MISTRAL_API_KEY="secret-mis-do-not-print",
        MISTRAL_MODEL="mistral-small-2603",
        MISTRAL_ENABLED=True,
        MISTRAL_PRIORITY=3,
        OPENROUTER_API_KEY="secret-or-do-not-print",
        OPENROUTER_MODEL="google/gemma-4-31b-it:free",
        OPENROUTER_ENABLED=True,
        OPENROUTER_PRIORITY=4,
        NVIDIA_API_KEY="secret-nv-do-not-print",
        NVIDIA_MODEL="nvidia/nemotron-3.5-lightning-30b-a3b",
        NVIDIA_ENABLED=True,
        NVIDIA_PRIORITY=5,
        HF_TOKEN="secret-hf-do-not-print",
        HF_MODEL="",  # unset model should be skipped cleanly by default run
        HF_ENABLED=True,
        HF_PRIORITY=6,
    )
    adapter = _MockSmokeAdapter(
        {
            "groq": AdapterResult(raw_text='{"ok": true}', token_usage={}, latency_ms=210),
            "gemini": AdapterResult(raw_text='{"ok": false}', token_usage={}, latency_ms=100),
            "mistral": ProviderRequestError(
                provider_name="mistral",
                error_kind="http_error",
                status_code=402,
                safe_message="mistral returned HTTP 402.",
            ),
            "openrouter": ProviderRequestError(
                provider_name="openrouter",
                error_kind="truncated",
                safe_message="openrouter truncated output (finish_reason=length).",
            ),
            "nvidia_nim": ProviderRequestError(
                provider_name="nvidia_nim",
                error_kind="truncated",
                safe_message="nvidia_nim returned empty reply (treated as truncated).",
            ),
        }
    )

    results = run_smoke_tests(
        settings=settings,
        gemini_adapter=adapter,
        openai_adapter=adapter,
    )
    by_name = {r.provider: r for r in results}
    assert list(by_name) == ["groq", "gemini", "mistral", "openrouter", "nvidia_nim"]
    assert by_name["groq"].passed is True
    assert by_name["groq"].latency_ms == 210
    assert by_name["gemini"].error_kind == "bad_json"
    assert by_name["gemini"].latency_ms is None
    assert by_name["mistral"].error_kind == "402"
    assert by_name["openrouter"].error_kind == "truncated"
    assert by_name["nvidia_nim"].error_kind == "empty"
    assert adapter.seen_max_tokens["nvidia_nim"] == 1500
    assert adapter.seen_max_tokens["groq"] == 1500

    rendered = format_smoke_report(results)
    assert "secret-" not in rendered
    assert "groq | model=openai/gpt-oss-120b | status=PASS | error=- | latency=210ms" in rendered
    assert "error=402 | latency=-" in rendered
