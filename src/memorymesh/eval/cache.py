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
        max_live_calls: int | None = None,
    ) -> None:
        self.gateway = gateway
        self.split = split
        self.provider_name = provider_name
        self.model_name = model_name
        self.use_cache = use_cache
        self.replay_only = replay_only
        self.sleep_seconds = max(0.0, sleep_seconds)
        self.max_live_calls = max_live_calls

        runs_dir.mkdir(parents=True, exist_ok=True)
        self.cache_path = runs_dir / (
            f"cache_{_safe_slug(split)}_{_safe_slug(provider_name)}_{_safe_slug(model_name)}.jsonl"
        )
        self._entries: dict[str, dict[str, Any]] = {}
        self.cache_hits = 0
        self.live_calls = 0
        self.fallback_count = 0
        self.total_tokens = 0
        self.sleep_wait_ms: float = 0.0
        self.successful_call_latencies_ms: list[float] = []
        self._seen_latency_keys: set[str] = set()
        self._case_seen_keys: set[str] = set()
        self._case_wait_ms: float = 0.0
        self._case_live_wall_ms: float = 0.0
        self._case_success_api_ms: float = 0.0
        self.abort_reason: str | None = None
        self._retried_short_429 = False

        legacy_latencies = self._load_legacy_call_latencies(runs_dir)

        if self.use_cache and self.cache_path.exists():
            for raw_line in self.cache_path.read_text(encoding="utf-8").splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                obj = json.loads(stripped)
                key = obj.get("cache_key")
                if isinstance(key, str):
                    if "latency_ms" not in obj:
                        recovered = self._match_legacy_latency(obj, legacy_latencies)
                        if recovered is not None:
                            obj["latency_ms"] = recovered
                    self._entries[key] = obj

    def _load_legacy_call_latencies(self, runs_dir: Path) -> dict[tuple[str, str, str], int]:
        """Recover measured call latencies from sibling `eval_*.jsonl` when cache lacks them."""
        lookup: dict[tuple[str, str, str], int] = {}
        slug = f"eval_{_safe_slug(self.split)}_{_safe_slug(self.provider_name)}.jsonl"
        log_path = runs_dir / slug
        if not log_path.exists():
            return lookup
        for raw_line in log_path.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except ValueError:
                continue
            if (
                entry.get("provider") != self.provider_name
                or entry.get("status") not in ("ok", "retry_ok")
                or not isinstance(entry.get("raw_output"), str)
                or entry.get("latency_ms") is None
            ):
                continue
            task = str(entry.get("task", ""))
            pver = str(entry.get("prompt_version", ""))
            try:
                if task == "extract":
                    model_obj = ExtractedClaim.model_validate_json(entry["raw_output"])
                    canon = json.dumps(model_obj.model_dump(), sort_keys=True, ensure_ascii=False)
                elif task == "decide":
                    prop_obj = ConflictDecisionProposal.model_validate_json(entry["raw_output"])
                    canon = json.dumps(
                        {
                            "decision": prop_obj.decision,
                            "reason": prop_obj.reason,
                            "is_novel": prop_obj.is_novel,
                            "relation_type": prop_obj.relation_type,
                            "confidence": prop_obj.confidence,
                        },
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                else:
                    continue
                lookup[(task, pver, canon)] = int(entry["latency_ms"])
            except Exception:  # noqa: BLE001
                continue
        return lookup

    @staticmethod
    def _match_legacy_latency(
        cached_obj: dict[str, Any],
        lookup: dict[tuple[str, str, str], int],
    ) -> int | None:
        if not lookup:
            return None
        task = str(cached_obj.get("task", ""))
        pver = str(cached_obj.get("prompt_version", ""))
        if task == "extract" and isinstance(cached_obj.get("claim"), dict):
            canon = json.dumps(cached_obj["claim"], sort_keys=True, ensure_ascii=False)
            return lookup.get((task, pver, canon))
        if task == "decide" and isinstance(cached_obj.get("proposal"), dict):
            prop = cached_obj["proposal"]
            canon = json.dumps(
                {
                    "decision": prop.get("decision"),
                    "reason": prop.get("reason"),
                    "is_novel": prop.get("is_novel"),
                    "relation_type": prop.get("relation_type"),
                    "confidence": prop.get("confidence"),
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            return lookup.get((task, pver, canon))
        return None

    def _sleep_tracked(self, seconds: float) -> None:
        if seconds <= 0.0:
            return
        t0 = time.perf_counter_ns()
        time.sleep(seconds)
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        self.sleep_wait_ms += elapsed_ms
        self._case_wait_ms += elapsed_ms

    def begin_case(self) -> None:
        """Reset per-case accumulators used to separate successful API time from waits."""
        self._case_seen_keys.clear()
        self._case_wait_ms = 0.0
        self._case_live_wall_ms = 0.0
        self._case_success_api_ms = 0.0

    def compute_case_latency_ms(self, total_case_wall_ms: float) -> float:
        """Return case latency excluding sleeps, rate-limit waits, and failed HTTP calls."""
        local_ms = max(0.0, total_case_wall_ms - self._case_wait_ms - self._case_live_wall_ms)
        return round(self._case_success_api_ms + local_ms, 3)

    def _record_success_latency(self, cache_key: str, latency_ms: int | None) -> None:
        if latency_ms is not None and cache_key not in self._case_seen_keys:
            self._case_seen_keys.add(cache_key)
            self._case_success_api_ms += float(latency_ms)
        if latency_ms is None or cache_key in self._seen_latency_keys:
            return
        self._seen_latency_keys.add(cache_key)
        self.successful_call_latencies_ms.append(float(latency_ms))

    def _append_cache(self, record: dict[str, Any]) -> None:
        if not self.use_cache:
            return
        self._entries[record["cache_key"]] = record
        with self.cache_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()

    def _check_fatal_rejection(self) -> str | None:
        """Inspect latest call log for fatal auth/model/quota rejections or brief 429 backoff."""
        for entry in reversed(self.gateway.call_history):
            if entry.provider != self.provider_name:
                continue
            if entry.status == "auth_error":
                self.abort_reason = f"401_auth_error ({entry.error_detail})"
                return "abort"
            if entry.status == "http_error" and entry.error_detail and "404" in entry.error_detail:
                self.abort_reason = f"404_model_not_found ({entry.error_detail})"
                return "abort"
            if entry.status == "daily_cap_exceeded":
                self.abort_reason = f"daily_cap_exceeded ({entry.error_detail})"
                return "abort"
            if entry.status == "rate_limit":
                wait_secs = entry.cooldown_applied_seconds
                # OpenRouter free-tier 429 often signals its ~50 RPD wall; abort cleanly.
                if (
                    self.provider_name != "openrouter"
                    and not self._retried_short_429
                    and 0.0 < wait_secs <= 65.0
                ):
                    self._retried_short_429 = True
                    return "retry_after_sleep"
                self.abort_reason = f"rate_limit_429 ({entry.error_detail})"
                return "abort"
            break
        return None

    def _sleep_for_rate_limit_once(self) -> None:
        cooldown = max(self.gateway.cooldown_remaining(self.provider_name), 15.0)
        wait_for = min(cooldown + 1.5, 65.0)
        self._sleep_tracked(wait_for)
        self.gateway.clear_cooldown(self.provider_name)

    def http_request_count(self) -> int:
        """Count actual outbound HTTP attempts recorded on gateway for this provider."""
        return sum(
            1
            for entry in self.gateway.call_history
            if entry.provider == self.provider_name
            and entry.status not in ("skipped_cooldown", "rule_fallback", "daily_cap_exceeded")
        )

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
            eng_str = str(cached["engine"])
            raw_lat = cached.get("latency_ms")
            lat_val = int(raw_lat) if raw_lat is not None else 0
            if eng_str == "rule_fallback":
                self.fallback_count += 1
            elif eng_str == "llm" and raw_lat is not None:
                self._record_success_latency(key, int(raw_lat))
            return ExtractionOutput(
                claim=ExtractedClaim.model_validate(cached["claim"]),
                engine=eng_str,
                provider=str(cached["provider"]),
                model_version=str(cached["model_version"]),
                prompt_version=str(cached["prompt_version"]),
                token_usage=tokens,
                latency_ms=lat_val,
            )

        if self.replay_only:
            raise RuntimeError(
                f"Cache miss during --replay-only for extract "
                f"case_id={case_id} ({self.provider_name})."
            )

        if self.live_calls > 0 and self.sleep_seconds > 0:
            self._sleep_tracked(self.sleep_seconds)

        t_call0 = time.perf_counter_ns()
        out = self.gateway.extract_with_meta(
            text,
            explicit_valid_from=explicit_valid_from,
            explicit_context=explicit_context,
            case_id=case_id,
            sequence_id=sequence_id,
        )
        self._case_live_wall_ms += (time.perf_counter_ns() - t_call0) / 1_000_000.0
        self.live_calls += 1
        self.total_tokens += int(out.token_usage.get("total_tokens", 0))
        if out.engine == "rule_fallback":
            action = self._check_fatal_rejection()
            if action == "retry_after_sleep":
                self._sleep_for_rate_limit_once()
                t_retry0 = time.perf_counter_ns()
                out = self.gateway.extract_with_meta(
                    text,
                    explicit_valid_from=explicit_valid_from,
                    explicit_context=explicit_context,
                    case_id=case_id,
                    sequence_id=sequence_id,
                )
                self._case_live_wall_ms += (time.perf_counter_ns() - t_retry0) / 1_000_000.0
                self.live_calls += 1
                self.total_tokens += int(out.token_usage.get("total_tokens", 0))
                if out.engine == "rule_fallback":
                    self._check_fatal_rejection()
            if out.engine == "rule_fallback":
                self.fallback_count += 1
                return out

        self._retried_short_429 = False
        if out.engine == "llm":
            self._record_success_latency(key, out.latency_ms)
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
                "latency_ms": out.latency_ms,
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
            raw_lat = cached.get("latency_ms")
            lat_val = int(raw_lat) if raw_lat is not None else 0
            if eng_str == "rule_fallback":
                self.fallback_count += 1
            elif eng_str == "llm" and raw_lat is not None:
                self._record_success_latency(key, int(raw_lat))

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
                latency_ms=lat_val,
                validation_status=str(cached.get("validation_status", "valid")),
            )

        if self.replay_only:
            raise RuntimeError(
                f"Cache miss during --replay-only for decide "
                f"case_id={case_id} ({self.provider_name})."
            )

        if candidates and self.live_calls > 0 and self.sleep_seconds > 0:
            self._sleep_tracked(self.sleep_seconds)

        t_call0 = time.perf_counter_ns()
        out = self.gateway.decide_with_meta(
            raw_text=raw_text,
            claim=claim,
            source=source,
            candidates=candidates,
            case_id=case_id,
            sequence_id=sequence_id,
        )
        self._case_live_wall_ms += (time.perf_counter_ns() - t_call0) / 1_000_000.0
        if candidates or not self.gateway.skip_decide_when_no_candidates:
            self.live_calls += 1
        self.total_tokens += int(out.token_usage.get("total_tokens", 0))

        if out.engine == "rule_fallback":
            action = self._check_fatal_rejection()
            if action == "retry_after_sleep":
                self._sleep_for_rate_limit_once()
                t_retry0 = time.perf_counter_ns()
                out = self.gateway.decide_with_meta(
                    raw_text=raw_text,
                    claim=claim,
                    source=source,
                    candidates=candidates,
                    case_id=case_id,
                    sequence_id=sequence_id,
                )
                self._case_live_wall_ms += (time.perf_counter_ns() - t_retry0) / 1_000_000.0
                if candidates or not self.gateway.skip_decide_when_no_candidates:
                    self.live_calls += 1
                self.total_tokens += int(out.token_usage.get("total_tokens", 0))
                if out.engine == "rule_fallback":
                    self._check_fatal_rejection()
            if out.engine == "rule_fallback":
                self.fallback_count += 1
                return out

        self._retried_short_429 = False
        if out.engine == "llm":
            self._record_success_latency(key, out.latency_ms)
        id_to_idx = {c.id: idx for idx, c in enumerate(candidates)}
        target_indices = [
            id_to_idx[tid] for tid in out.proposal.target_memory_ids if tid in id_to_idx
        ]
        unlisted_targets = [tid for tid in out.proposal.target_memory_ids if tid not in id_to_idx]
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
                "latency_ms": out.latency_ms,
                "validation_status": out.validation_status,
            }
        )
        return out
