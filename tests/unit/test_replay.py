"""Unit tests for deterministic LLM record/replay fixture store and gateway hooks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from memorymesh.config import Settings
from memorymesh.db.store import MemoryStore
from memorymesh.demo import seed_demo_scenario
from memorymesh.llm.base import AdapterResult, ProviderAdapter
from memorymesh.llm.gateway import LLMGateway
from memorymesh.llm.replay import (
    DEFAULT_REPLAY_FIXTURES_PATH,
    ReplayCacheMissError,
    ReplayFixtureFile,
)
from memorymesh.schemas import ExtractedClaim, MemoryRecord, SourceInput


class _RecordingStubAdapter(ProviderAdapter):
    """Fake adapter returning controlled JSON responses for record-mode testing."""

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: int = 0

    def complete(
        self,
        *,
        provider: Any,
        api_key: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        timeout_seconds: int,
    ) -> AdapterResult:
        _ = (provider, api_key, messages, temperature, max_tokens, timeout_seconds)
        if self.calls >= len(self._responses):
            raise AssertionError("Stub adapter exhausted expected calls.")
        raw = self._responses[self.calls]
        self.calls += 1
        return AdapterResult(
            raw_text=raw,
            latency_ms=12,
            token_usage={"input_tokens": 100, "output_tokens": 40, "total_tokens": 140},
        )


class _ForbiddenNetworkAdapter(ProviderAdapter):
    """Adapter that fails immediately if replay mode attempts a live provider call."""

    def complete(
        self,
        *,
        provider: Any,
        api_key: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        timeout_seconds: int,
    ) -> AdapterResult:
        _ = (provider, api_key, messages, temperature, max_tokens, timeout_seconds)
        raise AssertionError(
            "Live LLM adapter must never be invoked during MEMORYMESH_REPLAY=true."
        )


def _keyless_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "GEMINI_API_KEY": None,
        "GEMINI_ENABLED": False,
        "GROQ_API_KEY": None,
        "GROQ_ENABLED": False,
        "CEREBRAS_API_KEY": None,
        "CEREBRAS_ENABLED": False,
        "NVIDIA_API_KEY": None,
        "NVIDIA_ENABLED": False,
        "OPENROUTER_API_KEY": None,
        "OPENROUTER_ENABLED": False,
        "MISTRAL_API_KEY": None,
        "MISTRAL_ENABLED": False,
        "GITHUB_TOKEN": None,
        "GITHUB_ENABLED": False,
    }
    base.update(overrides)
    return Settings(**base)


def test_settings_and_gateway_reject_replay_and_record_together(tmp_path: Path) -> None:
    """Simultaneous MEMORYMESH_REPLAY=true and MEMORYMESH_RECORD=true fails clearly."""
    with pytest.raises(ValueError, match="cannot both be True"):
        _keyless_settings(
            MEMORYMESH_REPLAY=True,
            MEMORYMESH_RECORD=True,
            MEMORYMESH_REPLAY_FIXTURES_PATH=str(tmp_path / "f.json"),
        )

    settings = _keyless_settings()
    with pytest.raises(ValueError, match="cannot both be True"):
        LLMGateway(
            settings=settings,
            runs_dir=tmp_path / "runs",
            replay_mode=True,
            record_mode=True,
            replay_fixtures_path=tmp_path / "f.json",
        )


def test_record_and_replay_roundtrip_and_cache_miss_errors(tmp_path: Path) -> None:
    """Record writes hashed fixtures; keyless replay hydrates IDs and errors cleanly on miss."""
    fixtures_file = tmp_path / "fixtures.json"
    record_settings = _keyless_settings(
        GROQ_API_KEY="fake_test_key_only",
        GROQ_MODEL="fake-model",
        GROQ_ENABLED=True,
        MEMORYMESH_RECORD=True,
        MEMORYMESH_REPLAY_FIXTURES_PATH=str(fixtures_file),
    )

    extract_json = (
        '{"subject":"payment_gateway","predicate":"tls_version","object_value":"TLS 1.3",'
        '"normalized_claim":"payment_gateway requires TLS 1.3 in production.",'
        '"context_tags":{"env":"prod"},"valid_from_text":"2026-04-01T00:00:00Z",'
        '"valid_to_text":null,"date_precision":"exact","depends_on_subjects":[],'
        '"extraction_confidence":0.97,"is_negation_or_retirement":false}'
    )
    decide_json = (
        '{"decision":"REPLACE","target_memory_ids":["mem_run1_old"],'
        '"relation_type":"SUPERSEDES","reason":"TLS 1.3 supersedes TLS 1.2.",'
        '"confidence":0.95,"is_novel":false,"proposed_valid_from":"2026-04-01T00:00:00Z",'
        '"dependency_targets":[]}'
    )
    stub = _RecordingStubAdapter([extract_json, decide_json])
    gw_record = LLMGateway(
        settings=record_settings,
        openai_adapter=stub,
        gemini_adapter=_ForbiddenNetworkAdapter(),
        runs_dir=tmp_path / "runs_rec",
    )

    ext_out = gw_record.extract_with_meta(
        "As of April 2026, payment_gateway requires TLS 1.3 in production.",
        explicit_valid_from="2026-04-01T00:00:00Z",
        explicit_context={"env": "prod"},
    )
    assert ext_out.engine == "llm"
    assert ext_out.provider == "groq"

    old_cand = MemoryRecord(
        id="mem_run1_old",
        namespace="demo",
        subject_key="payment_gateway",
        predicate_key="tls_version",
        object_value="TLS 1.2",
        normalized_claim="payment_gateway requires TLS 1.2 in production.",
        raw_text="payment_gateway requires TLS 1.2 in production.",
        context_tags={"env": "prod"},
        valid_from="2025-01-01T00:00:00Z",
        valid_to=None,
        date_precision="exact",
        ingested_at="2025-01-01T00:00:00Z",
        status="active",
        confidence=0.95,
        source_id="src_1",
        extraction_engine="llm",
        extraction_provider="groq",
        model_version="openai/gpt-oss-120b",
        prompt_version="extract_v1",
        created_at="2025-01-01T00:00:00Z",
        updated_at="2025-01-01T00:00:00Z",
    )
    source = SourceInput(name="security_doc", source_type="official_doc", trust_score=0.95)
    dec_out = gw_record.decide_with_meta(
        raw_text="As of April 2026, payment_gateway requires TLS 1.3 in production.",
        claim=ext_out.claim,
        source=source,
        candidates=[old_cand],
    )
    assert dec_out.proposal.decision == "REPLACE"
    assert dec_out.proposal.target_memory_ids == ["mem_run1_old"]
    assert stub.calls == 2
    assert fixtures_file.exists()

    # Keyless replay in a fresh DB where candidate has a completely new generated mem_* ID.
    replay_settings = _keyless_settings(
        MEMORYMESH_REPLAY=True,
        MEMORYMESH_REPLAY_FIXTURES_PATH=str(fixtures_file),
    )
    gw_replay = LLMGateway(
        settings=replay_settings,
        openai_adapter=_ForbiddenNetworkAdapter(),
        gemini_adapter=_ForbiddenNetworkAdapter(),
        runs_dir=tmp_path / "runs_rep",
    )
    rep_ext = gw_replay.extract_with_meta(
        "As of April 2026, payment_gateway requires TLS 1.3 in production.",
        explicit_valid_from="2026-04-01T00:00:00Z",
        explicit_context={"env": "prod"},
    )
    assert rep_ext.engine == "llm"
    assert rep_ext.claim.object_value == "TLS 1.3"

    fresh_cand = old_cand.model_copy(update={"id": "mem_run2_rehydrated"})
    rep_dec = gw_replay.decide_with_meta(
        raw_text="As of April 2026, payment_gateway requires TLS 1.3 in production.",
        claim=rep_ext.claim,
        source=source,
        candidates=[fresh_cand],
    )
    assert rep_dec.proposal.decision == "REPLACE"
    assert rep_dec.proposal.target_memory_ids == ["mem_run2_rehydrated"]

    # Cache miss on uncached statement fails clearly (never silent fallback).
    with pytest.raises(ReplayCacheMissError, match="replay cache miss"):
        gw_replay.extract_with_meta("Uncached claim outside fixture cache.")

    # Switching prompt_version also changes the hash key and fails clearly.
    gw_other_prompt = LLMGateway(
        settings=replay_settings,
        decide_prompt_name="decide_v1",
        openai_adapter=_ForbiddenNetworkAdapter(),
        gemini_adapter=_ForbiddenNetworkAdapter(),
        runs_dir=tmp_path / "runs_other",
    )
    with pytest.raises(ReplayCacheMissError, match="decide_v1"):
        gw_other_prompt.decide_with_meta(
            raw_text="As of April 2026, payment_gateway requires TLS 1.3 in production.",
            claim=ExtractedClaim.model_validate(rep_ext.claim.model_dump()),
            source=source,
            candidates=[fresh_cand],
        )


def test_committed_demo_fixtures_replay_with_zero_keys_and_zero_network(tmp_path: Path) -> None:
    """Committed demo fixtures execute the 7-step demo deterministically offline."""
    assert DEFAULT_REPLAY_FIXTURES_PATH.exists(), "Committed demo replay fixtures are missing."
    fixture_raw = DEFAULT_REPLAY_FIXTURES_PATH.read_text(encoding="utf-8")
    for prefix in ("AIza", "gsk_", "nvapi-", "sk-or-", "ghp_", "github_pat_", "csk-"):
        assert prefix not in fixture_raw
    parsed = ReplayFixtureFile.model_validate_json(fixture_raw)
    assert len(parsed.entries) >= 11

    settings = _keyless_settings(
        MEMORYMESH_REPLAY=True,
        MEMORYMESH_REPLAY_FIXTURES_PATH=str(DEFAULT_REPLAY_FIXTURES_PATH),
    )
    store = MemoryStore(tmp_path / "demo_replay.db")
    gateway = LLMGateway(
        settings=settings,
        openai_adapter=_ForbiddenNetworkAdapter(),
        gemini_adapter=_ForbiddenNetworkAdapter(),
        runs_dir=tmp_path / "runs",
    )
    try:
        res = seed_demo_scenario(
            store=store,
            settings=settings,
            gateway=gateway,
            namespace="demo",
            use_recorded=False,
            reset=True,
            recorded_path=tmp_path / "unused.json",
        )
        assert res.recorded_run is True
        assert "replay" in res.mode_label.lower()
        assert len(res.steps) == 7

        decisions = [s.response.decision_event.decision for s in res.steps]
        assert decisions == [
            "COEXIST",
            "COEXIST",
            "REPLACE",
            "COEXIST",
            "REJECT",
            "COEXIST",
            "REJECT",
        ]
        assert res.steps[2].response.decision_event.decision_engine == "llm"
        assert res.steps[4].response.decision_event.decision_engine == "policy_guard"
        assert res.steps[5].response.memory is not None
        assert res.steps[5].response.memory.status == "superseded"
    finally:
        store.close()
