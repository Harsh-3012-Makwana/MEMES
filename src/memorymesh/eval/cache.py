"""Reproducible JSONL caching wrapper for LLMGateway eval runs inside `runs/`."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from memorymesh.engine.pipeline import DecisionOutput, ExtractionOutput
from memorymesh.llm.gateway import LLMGateway
from memorymesh.schemas import (
    ConflictDecisionProposal,
    DecisionEngineType,
    ExtractedClaim,
    MemoryRecord,
    SourceInput,
)


def _hash_payload(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _safe_slug(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in value)


@dataclass(frozen=True)
class CacheStats:
    """Counters summarizing live API vs cache replay vs fallback usage."""

    cache_hits: int
    live_calls: int
    fallback_count: int
    total_tokens: int


class CachedEvalGateway:
    """Caches validated ExtractionOutput and DecisionOutput per eval step in `runs/`."""

    def __init__(
        self,
        *,
        gateway: LLMGateway,
        split: str,
        provider_name: str,
        model_name: str,
        runs_dir: Path,
        use_cache: bool = True,
        replay_only: bool = False,
        sleep_seconds: float = 1.5,
    ) -> None:
        self.gateway = gateway
        self.split = split
        self.provider_name = provider_name
        self.model_name = model_name
        self.use_cache = use_cache
        self.replay_only = replay_only
        self.sleep_seconds = max(0.0, sleep_seconds)

        runs_dir.mkdir(parents=True, exist_ok=True)
        self.cache_path = runs_dir / (
            f"cache_{_safe_slug(split)}_{_safe_slug(provider_name)}_{_safe_slug(model_name)}.jsonl"
        )
        self._entries: dict[str, dict[str, Any]] = {}
        self.cache_hits = 0
        self.live_calls = 0
        self.fallback_count = 0
        self.total_tokens = 0
        self.abort_reason: str | None = None

        if self.use_cache and self.cache_path.exists():
            for raw_line in self.cache_path.read_text(encoding="utf-8").splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                obj = json.loads(stripped)
                key = obj.get("cache_key")
                if isinstance(key, str):
                    self._entries[key] = obj

    def _append_cache(self, record: dict[str, Any]) -> None:
        if not self.use_cache:
            return
        self._entries[record["cache_key"]] = record
        with self.cache_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()

    def _check_fatal_rejection(self) -> None:
        for entry in reversed(self.gateway.call_history):
            if entry.provider != self.provider_name:
                continue
            if entry.status == "auth_error":
                self.abort_reason = f"auth_error ({entry.error_detail})"
                return
            if entry.status == "http_error" and entry.error_detail and "404" in entry.error_detail:
                self.abort_reason = f"model_not_found ({entry.error_detail})"
                return
            break

    def stats(self) -> CacheStats:
        return CacheStats(
            cache_hits=self.cache_hits,
            live_calls=self.live_calls,
            fallback_count=self.fallback_count,
            total_tokens=self.total_tokens,
        )

    def extract_with_meta(
        self,
        text: str,
        *,
        explicit_valid_from: str | None = None,
        explicit_context: dict[str, str] | None = None,
        case_id: str | None = None,
        sequence_id: str | None = None,
    ) -> ExtractionOutput:
        key = _hash_payload(
            {
                "task": "extract",
                "text": text,
                "explicit_valid_from": explicit_valid_from,
                "explicit_context": explicit_context or {},
                "provider": self.provider_name,
                "model": self.model_name,
                "prompt": self.gateway.extract_prompt_name,
            }
        )
        if self.use_cache and key in self._entries:
            cached = self._entries[key]
            self.cache_hits += 1
            tokens = dict(cached.get("token_usage", {}))
            self.total_tokens += int(tokens.get("total_tokens", 0))
            if cached["engine"] == "rule_fallback":
                self.fallback_count += 1
            return ExtractionOutput(
                claim=ExtractedClaim.model_validate(cached["claim"]),
                engine=str(cached["engine"]),
                provider=str(cached["provider"]),
                model_version=str(cached["model_version"]),
                prompt_version=str(cached["prompt_version"]),
                token_usage=tokens,
            )

        if self.replay_only:
            raise RuntimeError(
                f"Cache miss during --replay-only for extract "
                f"case_id={case_id} ({self.provider_name})."
            )

        if self.live_calls > 0 and self.sleep_seconds > 0:
            time.sleep(self.sleep_seconds)

        out = self.gateway.extract_with_meta(
            text,
            explicit_valid_from=explicit_valid_from,
            explicit_context=explicit_context,
            case_id=case_id,
            sequence_id=sequence_id,
        )
        self.live_calls += 1
        self.total_tokens += int(out.token_usage.get("total_tokens", 0))
        if out.engine == "rule_fallback":
            self.fallback_count += 1
            self._check_fatal_rejection()
        else:
            # Only cache valid LLM outputs (or non-fatal fallback if desired; do not cache 401/404)
            self._append_cache(
                {
                    "cache_key": key,
                    "task": "extract",
                    "case_id": case_id,
                    "claim": out.claim.model_dump(),
                    "engine": out.engine,
                    "provider": out.provider,
                    "model_version": out.model_version,
                    "prompt_version": out.prompt_version,
                    "token_usage": out.token_usage,
                }
            )
        return out

    def decide_with_meta(
        self,
        *,
        raw_text: str,
        claim: ExtractedClaim,
        source: SourceInput,
        candidates: list[MemoryRecord],
        case_id: str | None = None,
        sequence_id: str | None = None,
    ) -> DecisionOutput:
        cand_signature = [
            {
                "subject": c.subject_key,
                "predicate": c.predicate_key,
                "object": c.object_value,
                "context": c.context_tags,
                "status": c.status,
                "valid_from": c.valid_from,
                "claim": c.normalized_claim,
            }
            for c in candidates
        ]
        key = _hash_payload(
            {
                "task": "decide",
                "case_id": case_id,
                "raw_text": raw_text,
                "claim": claim.model_dump(),
                "source": source.model_dump(),
                "candidates": cand_signature,
                "provider": self.provider_name,
                "model": self.model_name,
                "prompt": self.gateway.decide_prompt_name,
            }
        )
        if self.use_cache and key in self._entries:
            cached = self._entries[key]
            self.cache_hits += 1
            tokens = dict(cached.get("token_usage", {}))
            self.total_tokens += int(tokens.get("total_tokens", 0))
            eng_str = str(cached["engine"])
            if eng_str == "rule_fallback":
                self.fallback_count += 1

            raw_prop = dict(cached["proposal"])
            # Map positional candidate indices back to current SQLite IDs + preserve unlisted IDs
            mapped_targets = [
                candidates[i].id for i in cached.get("target_indices", []) if i < len(candidates)
            ] + list(cached.get("unlisted_targets", []))
            mapped_deps = [
                candidates[i].id for i in cached.get("dep_indices", []) if i < len(candidates)
            ] + list(cached.get("unlisted_deps", []))
            raw_prop["target_memory_ids"] = mapped_targets
            raw_prop["dependency_targets"] = mapped_deps

            return DecisionOutput(
                proposal=ConflictDecisionProposal.model_validate(raw_prop),
                engine=eng_str,  # type: ignore[arg-type]
                provider=str(cached["provider"]),
                model_version=str(cached["model_version"]),
                prompt_version=str(cached["prompt_version"]),
                token_usage=tokens,
                validation_status=str(cached.get("validation_status", "valid")),
            )

        if self.replay_only:
            raise RuntimeError(
                f"Cache miss during --replay-only for decide "
                f"case_id={case_id} ({self.provider_name})."
            )

        if candidates and self.live_calls > 0 and self.sleep_seconds > 0:
            time.sleep(self.sleep_seconds)

        out = self.gateway.decide_with_meta(
            raw_text=raw_text,
            claim=claim,
            source=source,
            candidates=candidates,
            case_id=case_id,
            sequence_id=sequence_id,
        )
        if candidates or not self.gateway.skip_decide_when_no_candidates:
            self.live_calls += 1
        self.total_tokens += int(out.token_usage.get("total_tokens", 0))

        engine_val: DecisionEngineType = out.engine
        if engine_val == "rule_fallback":
            self.fallback_count += 1
            self._check_fatal_rejection()
        else:
            id_to_idx = {c.id: idx for idx, c in enumerate(candidates)}
            target_indices = [
                id_to_idx[tid] for tid in out.proposal.target_memory_ids if tid in id_to_idx
            ]
            unlisted_targets = [
                tid for tid in out.proposal.target_memory_ids if tid not in id_to_idx
            ]
            dep_indices = [
                id_to_idx[did] for did in out.proposal.dependency_targets if did in id_to_idx
            ]
            unlisted_deps = [did for did in out.proposal.dependency_targets if did not in id_to_idx]

            self._append_cache(
                {
                    "cache_key": key,
                    "task": "decide",
                    "case_id": case_id,
                    "proposal": out.proposal.model_dump(),
                    "target_indices": target_indices,
                    "unlisted_targets": unlisted_targets,
                    "dep_indices": dep_indices,
                    "unlisted_deps": unlisted_deps,
                    "engine": out.engine,
                    "provider": out.provider,
                    "model_version": out.model_version,
                    "prompt_version": out.prompt_version,
                    "token_usage": out.token_usage,
                    "validation_status": out.validation_status,
                }
            )
        return out
