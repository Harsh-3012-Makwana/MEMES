"""Unit tests for Step 2D `--engine llm` eval, `runs/` caching/replay, and suite reporting."""

from __future__ import annotations

import json
from pathlib import Path

from memorymesh.config import ProviderConfig, Settings
from memorymesh.eval.run import (
    evaluate_cases,
    evaluate_multi_provider_suite,
    format_suite_report_markdown,
    load_eval_cases,
)
from memorymesh.llm.base import AdapterResult, ProviderRequestError
from memorymesh.llm.gateway import LLMGateway


class _CountingFakeAdapter:
    def __init__(self, *, fail_auth: bool = False) -> None:
        self.calls = 0
        self.fail_auth = fail_auth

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
        del api_key, temperature, max_tokens, timeout_seconds
        self.calls += 1
        if self.fail_auth:
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="auth_error",
                status_code=401,
                safe_message=f"{provider.name} HTTP 401",
            )
        user_msg = messages[-1]["content"]
        if "<untrusted_input>" in user_msg:
            if "PostgreSQL" in user_msg:
                payload = {
                    "subject": "billing_db",
                    "predicate": "database_engine",
                    "object_value": "PostgreSQL 15",
                    "normalized_claim": "billing_db runs PostgreSQL 15 in prod.",
                    "context_tags": {"env": "prod"},
                    "valid_from_text": "2025-02-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": [],
                    "extraction_confidence": 0.95,
                    "is_negation_or_retirement": False,
                }
            else:
                payload = {
                    "subject": "invoice_worker",
                    "predicate": "depends_on",
                    "object_value": "billing_db",
                    "normalized_claim": "invoice_worker queries billing_db directly.",
                    "context_tags": {"env": "prod"},
                    "valid_from_text": "2025-03-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": ["billing_db"],
                    "extraction_confidence": 0.9,
                    "is_negation_or_retirement": False,
                }
            return AdapterResult(
                raw_text=json.dumps(payload),
                token_usage={"input_tokens": 10, "output_tokens": 8, "total_tokens": 18},
                latency_ms=5,
            )

        data_section = user_msg.split("<stored_memory_data>", 1)[1].split(
            "</stored_memory_data>", 1
        )[0]
        first_cand = json.loads(data_section.strip().splitlines()[0])
        return AdapterResult(
            raw_text=json.dumps(
                {
                    "decision": "COEXIST",
                    "target_memory_ids": [first_cand["id"]],
                    "relation_type": "DEPENDS_ON",
                    "reason": "invoice_worker depends on billing_db.",
                    "confidence": 0.9,
                    "is_novel": False,
                    "proposed_valid_from": None,
                    "dependency_targets": [first_cand["id"]],
                }
            ),
            token_usage={"input_tokens": 14, "output_tokens": 9, "total_tokens": 23},
            latency_ms=6,
        )


def test_eval_llm_caches_outputs_and_replays_without_api_calls(tmp_path: Path) -> None:
    """Running --engine llm caches raw outputs and --replay-only hits zero API calls."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        GROQ_API_KEY="fake-groq",
        GROQ_MODEL="fake-groq-model",
        GROQ_ENABLED=True,
        GROQ_PRIORITY=1,
    )
    eval_dir = Path(__file__).resolve().parents[2] / "eval"
    cases = load_eval_cases("dev", eval_dir=eval_dir)[:2]

    adapter = _CountingFakeAdapter()
    gw = LLMGateway(
        settings=settings,
        openai_adapter=adapter,
        runs_dir=tmp_path / "runs",
        run_id="eval_test_1",
        allow_failover=False,
        preferred_provider="groq",
    )

    first = evaluate_cases(
        cases=cases,
        split="dev",
        engine="llm",
        provider="groq",
        settings=settings,
        gateway=gw,
        runs_dir=tmp_path / "runs",
        use_cache=True,
        replay_only=False,
        sleep_seconds=0.0,
        include_always_coexist=True,
    )
    assert first.live_calls == 4
    assert first.cache_hits == 1  # dev_02 recall@5 extract reused during ingest
    assert first.total_tokens > 0
    assert [r.engine_label for r in first.comparison_rows] == [
        "always_coexist (trivial)",
        "rule_baseline",
        "llm:groq (fake-groq-model)",
    ]

    # Second run with replay_only=True must make ZERO adapter calls
    calls_before_replay = adapter.calls
    replayed = evaluate_cases(
        cases=cases,
        split="dev",
        engine="llm",
        provider="groq",
        settings=settings,
        gateway=gw,
        runs_dir=tmp_path / "runs",
        use_cache=True,
        replay_only=True,
        sleep_seconds=0.0,
        include_always_coexist=False,
    )
    assert adapter.calls == calls_before_replay
    assert replayed.live_calls == 0
    assert replayed.cache_hits == 5
    assert replayed.overall_accuracy == first.overall_accuracy


def test_multi_provider_suite_skips_missing_and_disabled_cleanly(tmp_path: Path) -> None:
    """Multi-provider suite reports missing/disabled providers cleanly without failing."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        GEMINI_API_KEY=None,
        GEMINI_ENABLED=True,
        GEMINI_MODEL="some-model",
        GROQ_API_KEY="fake-groq",
        GROQ_ENABLED=False,
        GROQ_MODEL="some-groq",
    )
    eval_dir = Path(__file__).resolve().parents[2] / "eval"
    cases = load_eval_cases("dev", eval_dir=eval_dir)[:4]

    suite = evaluate_multi_provider_suite(
        cases=cases,
        split="dev",
        settings=settings,
        runs_dir=tmp_path / "runs",
        sleep_seconds=0.0,
    )
    assert "gemini" in suite.skipped_providers
    assert "groq" in suite.skipped_providers
    md = format_suite_report_markdown(suite)
    assert "always_coexist (trivial)" in md
    assert "rule_baseline" in md
    assert "Skipped / Rejected Providers" in md
