"""Multi-provider LLMGateway with per-provider locks, cooldowns, validation retry, and fallback.

Hard Rules #6, #7, #8, #11:
- Models, priorities, timeouts, and cooldowns come exclusively from config/env.
- One request at a time per provider via per-provider locks.
- Honor Retry-After headers; apply per-provider cooldown on 429/timeout/invalid JSON.
- Retry once with validation error on bad JSON; validate every provider uniformly via Pydantic.
- Degrade cleanly to `rule_fallback` when all configured providers fail or cool down.
- Save raw outputs + telemetry per call into git-ignored `runs/` (never logging API keys).
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypeVar

from pydantic import BaseModel, ValidationError

from memorymesh.config import ProviderConfig, Settings, get_settings
from memorymesh.engine.pipeline import DecisionOutput, ExtractionOutput
from memorymesh.engine.rules import RuleDecider, RuleExtractor
from memorymesh.llm.base import (
    ProviderAdapter,
    ProviderRequestError,
    redact_secret,
    strip_json_fences,
)
from memorymesh.llm.gemini_adapter import GeminiAdapter
from memorymesh.llm.openai_compat import OpenAICompatClient
from memorymesh.llm.prompts import escape_xml_delimiters, load_prompt
from memorymesh.llm.replay import (
    LLMReplayStore,
    ReplayFixtureEntry,
    ReplayStage,
    canonicalize_decide_input,
    canonicalize_extract_input,
    compute_replay_key,
    hydrate_candidate_ids,
    template_candidate_ids,
)
from memorymesh.normalize import utc_now_iso
from memorymesh.schemas import (
    ConflictDecisionProposal,
    ExtractedClaim,
    MemoryRecord,
    SourceInput,
)

TModel = TypeVar("TModel", bound=BaseModel)


@dataclass(frozen=True)
class CallLogEntry:
    """Telemetry and raw model output captured for reproducibility in `runs/`."""

    timestamp: str
    run_id: str
    case_id: str | None
    sequence_id: str | None
    task: Literal["extract", "decide"]
    provider: str
    model: str
    prompt_version: str
    attempt_number: int
    status: str
    validation_status: str
    latency_ms: int
    token_usage: dict[str, int]
    cooldown_applied_seconds: float
    raw_output: str | None
    error_detail: str | None


class LLMGateway:
    """Unified multi-provider LLM router implementing ClaimExtractor and ConflictDecider."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        gemini_adapter: ProviderAdapter | None = None,
        openai_adapter: ProviderAdapter | None = None,
        run_id: str | None = None,
        runs_dir: Path | str | None = None,
        clock: Callable[[], float] | None = None,
        extract_prompt_name: str | None = None,
        decide_prompt_name: str | None = None,
        preferred_provider: str | None = None,
        allow_failover: bool = True,
        skip_decide_when_no_candidates: bool = True,
        replay_mode: bool | None = None,
        record_mode: bool | None = None,
        replay_fixtures_path: Path | str | None = None,
        replay_store: LLMReplayStore | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.gemini_adapter: ProviderAdapter = gemini_adapter or GeminiAdapter()
        self.openai_adapter: ProviderAdapter = openai_adapter or OpenAICompatClient()
        self.run_id = run_id or f"run_{uuid.uuid4().hex[:10]}"
        resolved_runs = (
            Path(runs_dir) if runs_dir is not None else Path(self.settings.MEMORYMESH_RUNS_DIR)
        )
        self.runs_dir = resolved_runs
        self._clock = clock or time.monotonic
        self.extract_prompt_name = (
            extract_prompt_name or self.settings.MEMORYMESH_EXTRACT_PROMPT_NAME
        )
        self.decide_prompt_name = decide_prompt_name or self.settings.MEMORYMESH_DECIDE_PROMPT_NAME
        self.preferred_provider = preferred_provider
        self.allow_failover = allow_failover
        self.skip_decide_when_no_candidates = skip_decide_when_no_candidates
        self.replay_mode = (
            bool(self.settings.MEMORYMESH_REPLAY) if replay_mode is None else bool(replay_mode)
        )
        self.record_mode = (
            bool(self.settings.MEMORYMESH_RECORD) if record_mode is None else bool(record_mode)
        )
        if self.replay_mode and self.record_mode:
            raise ValueError("MEMORYMESH_REPLAY and MEMORYMESH_RECORD cannot both be True.")
        self.replay_store = replay_store or LLMReplayStore(
            replay_fixtures_path or self.settings.MEMORYMESH_REPLAY_FIXTURES_PATH
        )

        self._rule_extractor = RuleExtractor()
        self._rule_decider = RuleDecider(engine_name="rule_fallback")

        self._state_lock = threading.Lock()
        self._provider_locks: dict[str, threading.Lock] = {}
        self._cooldown_until: dict[str, float] = {}
        self._log_lock = threading.Lock()
        self.call_history: list[CallLogEntry] = []
        self._daily_usage_path = self.runs_dir / "daily_llm_usage.json"
        self._daily_calls_date: str | None = None
        self._daily_calls_count: int = 0

    def _get_provider_lock(self, name: str) -> threading.Lock:
        with self._state_lock:
            lock = self._provider_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._provider_locks[name] = lock
            return lock

    def is_in_cooldown(self, provider_name: str) -> bool:
        """Return True if the provider is currently inside its cooldown window."""
        return self.cooldown_remaining(provider_name) > 0.0

    def cooldown_remaining(self, provider_name: str) -> float:
        """Return remaining cooldown seconds (0.0 if ready)."""
        with self._state_lock:
            expiry = self._cooldown_until.get(provider_name, 0.0)
        rem = expiry - self._clock()
        return round(max(0.0, rem), 3)

    def _set_cooldown(self, provider_name: str, seconds: float) -> float:
        duration = max(0.0, seconds)
        with self._state_lock:
            self._cooldown_until[provider_name] = max(
                self._cooldown_until.get(provider_name, 0.0),
                self._clock() + duration,
            )
        return duration

    def clear_cooldown(self, provider_name: str) -> None:
        """Reset cooldown timer for a provider (used after an explicit Retry-After sleep)."""
        with self._state_lock:
            self._cooldown_until.pop(provider_name, None)

    @staticmethod
    def _current_utc_day() -> str:
        return datetime.now(UTC).strftime("%Y-%m-%d")

    def _load_daily_usage_locked(self, today: str) -> int:
        if self._daily_calls_date == today:
            return self._daily_calls_count
        count = 0
        if self._daily_usage_path.exists():
            try:
                raw = json.loads(self._daily_usage_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("date") == today:
                    count = max(0, int(raw.get("count", 0)))
            except (OSError, ValueError, TypeError):
                count = 0
        self._daily_calls_date = today
        self._daily_calls_count = count
        return count

    def _save_daily_usage_locked(self, today: str, count: int) -> None:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        payload = {"date": today, "count": count}
        self._daily_usage_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_daily_usage(self) -> tuple[str, int, int]:
        """Return (utc_day, calls_used_today, daily_cap)."""
        today = self._current_utc_day()
        with self._state_lock:
            count = self._load_daily_usage_locked(today)
        return today, count, int(self.settings.MEMORYMESH_DAILY_LLM_CALL_CAP)

    def is_daily_cap_reached(self) -> bool:
        """Return True if today's persisted LLM call budget is exhausted."""
        _day, count, cap = self.get_daily_usage()
        return cap <= 0 or count >= cap

    def _consume_daily_quota(self) -> tuple[bool, int, int]:
        today = self._current_utc_day()
        cap = int(self.settings.MEMORYMESH_DAILY_LLM_CALL_CAP)
        with self._state_lock:
            count = self._load_daily_usage_locked(today)
            if cap <= 0 or count >= cap:
                return False, count, cap
            count += 1
            self._daily_calls_date = today
            self._daily_calls_count = count
            self._save_daily_usage_locked(today, count)
            return True, count, cap

    @staticmethod
    def _format_failover_notices(
        events: list[tuple[str, str]],
        *,
        used_target: str,
        daily_cap: int,
    ) -> tuple[str, ...]:
        notices: list[str] = []
        for pname, reason in events:
            if reason == "no_providers":
                msg = f"No live LLM provider configured; used {used_target}."
            elif reason == "daily_cap":
                msg = f"Daily LLM call cap ({daily_cap}) reached; used {used_target}."
            elif reason == "cooldown":
                msg = f"Provider {pname} skipped (cooldown), used {used_target}."
            else:
                msg = f"Provider {pname} failed ({reason}), used {used_target}."
            if msg not in notices:
                notices.append(msg)
        return tuple(notices)

    def _get_candidate_providers(self) -> list[tuple[ProviderConfig, str]]:
        registry = self.settings.get_provider_registry()
        eligible: list[tuple[ProviderConfig, str]] = []
        for cfg in registry:
            if cfg.retired or not cfg.enabled or not cfg.model.strip():
                continue
            api_key = self.settings.get_secret_value(cfg.api_key_env_var)
            if api_key is None:
                continue
            if self.preferred_provider is None and not cfg.in_failover_chain:
                continue
            if (
                self.preferred_provider is not None
                and not self.allow_failover
                and cfg.name != self.preferred_provider
            ):
                continue
            if (
                self.preferred_provider is not None
                and cfg.name != self.preferred_provider
                and not cfg.in_failover_chain
            ):
                continue
            eligible.append((cfg, api_key))

        if self.preferred_provider is not None and self.allow_failover:
            eligible.sort(
                key=lambda pair: (
                    0 if pair[0].name == self.preferred_provider else 1,
                    pair[0].priority,
                )
            )
        return eligible

    def _collect_known_secrets(self) -> list[str]:
        secrets: list[str] = []
        for cfg in self.settings.get_provider_registry():
            val = self.settings.get_secret_value(cfg.api_key_env_var)
            if val:
                secrets.append(val)
        return secrets

    def _record_call(self, entry: CallLogEntry) -> None:
        secrets = self._collect_known_secrets()
        raw_out = entry.raw_output
        err_det = entry.error_detail
        for sec in secrets:
            if raw_out is not None:
                raw_out = redact_secret(raw_out, sec)
            if err_det is not None:
                err_det = redact_secret(err_det, sec)

        sanitized = CallLogEntry(
            timestamp=entry.timestamp,
            run_id=entry.run_id,
            case_id=entry.case_id,
            sequence_id=entry.sequence_id,
            task=entry.task,
            provider=entry.provider,
            model=entry.model,
            prompt_version=entry.prompt_version,
            attempt_number=entry.attempt_number,
            status=entry.status,
            validation_status=entry.validation_status,
            latency_ms=entry.latency_ms,
            token_usage=entry.token_usage,
            cooldown_applied_seconds=entry.cooldown_applied_seconds,
            raw_output=raw_out,
            error_detail=err_det,
        )
        with self._log_lock:
            self.call_history.append(sanitized)
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.runs_dir / f"{self.run_id}.jsonl"
            line = json.dumps(sanitized.__dict__, ensure_ascii=False)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def _adapter_for(self, cfg: ProviderConfig) -> ProviderAdapter:
        if cfg.provider_type == "gemini":
            return self.gemini_adapter
        return self.openai_adapter

    def _invoke_validated(
        self,
        *,
        task: Literal["extract", "decide"],
        prompt_version: str,
        system_prompt: str,
        user_prompt: str,
        schema_cls: type[TModel],
        case_id: str | None = None,
        sequence_id: str | None = None,
    ) -> tuple[
        tuple[TModel, ProviderConfig, str, int, dict[str, int], str] | None,
        list[tuple[str, str]],
    ]:
        """Run failover chain with per-provider serialization, cooldowns, and JSON retry."""
        candidates = self._get_candidate_providers()
        max_schema_retries = self.settings.MEMORYMESH_MAX_SCHEMA_RETRIES
        base_cooldown = float(self.settings.MEMORYMESH_PROVIDER_COOLDOWN_SECONDS)
        provider_events: list[tuple[str, str]] = []

        if not candidates:
            provider_events.append(("none", "no_providers"))
            return None, provider_events

        for cfg, api_key in candidates:
            if self.is_in_cooldown(cfg.name):
                provider_events.append((cfg.name, "cooldown"))
                self._record_call(
                    CallLogEntry(
                        timestamp=utc_now_iso(),
                        run_id=self.run_id,
                        case_id=case_id,
                        sequence_id=sequence_id,
                        task=task,
                        provider=cfg.name,
                        model=cfg.model,
                        prompt_version=prompt_version,
                        attempt_number=0,
                        status="skipped_cooldown",
                        validation_status="skipped",
                        latency_ms=0,
                        token_usage={},
                        cooldown_applied_seconds=self.cooldown_remaining(cfg.name),
                        raw_output=None,
                        error_detail="Provider currently in cooldown.",
                    )
                )
                continue

            adapter = self._adapter_for(cfg)
            provider_lock = self._get_provider_lock(cfg.name)

            # Enforce strictly one active request at a time per provider
            with provider_lock:
                if self.is_in_cooldown(cfg.name):
                    provider_events.append((cfg.name, "cooldown"))
                    continue

                messages: list[dict[str, str]] = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ]
                merged_usage: dict[str, int] = {}
                total_latency = 0

                for attempt in range(1, max_schema_retries + 2):
                    allowed, _used, cap = self._consume_daily_quota()
                    if not allowed:
                        provider_events.append(("none", "daily_cap"))
                        self._record_call(
                            CallLogEntry(
                                timestamp=utc_now_iso(),
                                run_id=self.run_id,
                                case_id=case_id,
                                sequence_id=sequence_id,
                                task=task,
                                provider=cfg.name,
                                model=cfg.model,
                                prompt_version=prompt_version,
                                attempt_number=attempt,
                                status="daily_cap_exceeded",
                                validation_status="daily_cap",
                                latency_ms=0,
                                token_usage={},
                                cooldown_applied_seconds=0.0,
                                raw_output=None,
                                error_detail=f"Daily LLM call cap ({cap}) reached.",
                            )
                        )
                        return None, provider_events

                    call_max_tokens = cfg.max_tokens or self.settings.MEMORYMESH_LLM_MAX_TOKENS
                    try:
                        res = adapter.complete(
                            provider=cfg,
                            api_key=api_key,
                            messages=messages,
                            temperature=self.settings.MEMORYMESH_LLM_TEMPERATURE,
                            max_tokens=call_max_tokens,
                            timeout_seconds=self.settings.MEMORYMESH_DEFAULT_TIMEOUT_SECONDS,
                        )
                    except ProviderRequestError as exc:
                        if exc.error_kind in ("truncated", "empty_response"):
                            will_retry = attempt <= max_schema_retries
                            applied = (
                                0.0
                                if (will_retry or not self.allow_failover)
                                else self._set_cooldown(cfg.name, base_cooldown)
                            )
                            self._record_call(
                                CallLogEntry(
                                    timestamp=utc_now_iso(),
                                    run_id=self.run_id,
                                    case_id=case_id,
                                    sequence_id=sequence_id,
                                    task=task,
                                    provider=cfg.name,
                                    model=cfg.model,
                                    prompt_version=prompt_version,
                                    attempt_number=attempt,
                                    status="truncated_retry" if will_retry else "truncated",
                                    validation_status=(
                                        "truncated_retry" if will_retry else "truncated"
                                    ),
                                    latency_ms=0,
                                    token_usage={},
                                    cooldown_applied_seconds=applied,
                                    raw_output=None,
                                    error_detail=exc.safe_message,
                                )
                            )
                            if will_retry:
                                continue
                            provider_events.append((cfg.name, "truncated"))
                            break

                        provider_events.append((cfg.name, exc.error_kind))
                        cooldown_secs = (
                            max(base_cooldown, 300.0)
                            if exc.error_kind == "auth_error"
                            else max(base_cooldown, exc.retry_after_seconds or 0.0)
                        )
                        applied = self._set_cooldown(cfg.name, cooldown_secs)
                        self._record_call(
                            CallLogEntry(
                                timestamp=utc_now_iso(),
                                run_id=self.run_id,
                                case_id=case_id,
                                sequence_id=sequence_id,
                                task=task,
                                provider=cfg.name,
                                model=cfg.model,
                                prompt_version=prompt_version,
                                attempt_number=attempt,
                                status=exc.error_kind,
                                validation_status="provider_error",
                                latency_ms=0,
                                token_usage={},
                                cooldown_applied_seconds=applied,
                                raw_output=None,
                                error_detail=exc.safe_message,
                            )
                        )
                        break

                    total_latency += res.latency_ms
                    for tk, tv in res.token_usage.items():
                        merged_usage[tk] = merged_usage.get(tk, 0) + tv

                    cleaned_json = strip_json_fences(res.raw_text)
                    try:
                        validated = schema_cls.model_validate_json(cleaned_json)
                    except (ValidationError, json.JSONDecodeError) as val_exc:
                        err_summary = str(val_exc)[:500]
                        will_retry = attempt <= max_schema_retries
                        applied = (
                            0.0
                            if (will_retry or not self.allow_failover)
                            else self._set_cooldown(cfg.name, base_cooldown)
                        )
                        self._record_call(
                            CallLogEntry(
                                timestamp=utc_now_iso(),
                                run_id=self.run_id,
                                case_id=case_id,
                                sequence_id=sequence_id,
                                task=task,
                                provider=cfg.name,
                                model=cfg.model,
                                prompt_version=prompt_version,
                                attempt_number=attempt,
                                status="invalid_json_retry" if will_retry else "invalid_json",
                                validation_status="validation_failed",
                                latency_ms=res.latency_ms,
                                token_usage=res.token_usage,
                                cooldown_applied_seconds=applied,
                                raw_output=res.raw_text,
                                error_detail=err_summary,
                            )
                        )
                        if will_retry:
                            messages.append({"role": "assistant", "content": res.raw_text})
                            messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        "Your previous response failed strict JSON/schema "
                                        f"validation with error: {err_summary}. "
                                        "Reply with ONLY valid JSON matching the exact schema."
                                    ),
                                }
                            )
                            continue
                        provider_events.append((cfg.name, "invalid_json"))
                        break

                    val_tag = "valid" if attempt == 1 else "valid_after_retry"
                    self._record_call(
                        CallLogEntry(
                            timestamp=utc_now_iso(),
                            run_id=self.run_id,
                            case_id=case_id,
                            sequence_id=sequence_id,
                            task=task,
                            provider=cfg.name,
                            model=cfg.model,
                            prompt_version=prompt_version,
                            attempt_number=attempt,
                            status="ok" if attempt == 1 else "retry_ok",
                            validation_status=val_tag,
                            latency_ms=res.latency_ms,
                            token_usage=res.token_usage,
                            cooldown_applied_seconds=0.0,
                            raw_output=res.raw_text,
                            error_detail=None,
                        )
                    )
                    return (
                        validated,
                        cfg,
                        val_tag,
                        res.latency_ms,
                        merged_usage,
                        res.raw_text,
                    ), provider_events

        return None, provider_events

    def _replay_lookup_validated(
        self,
        *,
        task: ReplayStage,
        prompt_version: str,
        cache_key: str,
        schema_cls: type[TModel],
        input_summary: str,
        ordered_candidates: list[MemoryRecord] | None = None,
        case_id: str | None = None,
        sequence_id: str | None = None,
    ) -> tuple[TModel, ReplayFixtureEntry]:
        """Load cached LLM output by hash and validate it against `schema_cls`."""
        entry = self.replay_store.lookup(
            cache_key,
            stage=task,
            prompt_version=prompt_version,
            input_summary=input_summary,
        )
        raw_text = (
            hydrate_candidate_ids(entry.raw_output, ordered_candidates)
            if ordered_candidates
            else entry.raw_output
        )
        cleaned_json = strip_json_fences(raw_text)
        validated = schema_cls.model_validate_json(cleaned_json)
        self._record_call(
            CallLogEntry(
                timestamp=utc_now_iso(),
                run_id=self.run_id,
                case_id=case_id,
                sequence_id=sequence_id,
                task=task,
                provider=entry.provider,
                model=entry.model,
                prompt_version=prompt_version,
                attempt_number=1,
                status="replay_ok",
                validation_status=entry.validation_status,
                latency_ms=0,
                token_usage=entry.token_usage,
                cooldown_applied_seconds=0.0,
                raw_output=raw_text,
                error_detail=None,
            )
        )
        return validated, entry

    def extract_with_meta(
        self,
        text: str,
        *,
        explicit_valid_from: str | None = None,
        explicit_context: dict[str, str] | None = None,
        case_id: str | None = None,
        sequence_id: str | None = None,
    ) -> ExtractionOutput:
        """Extract structured claim via failover chain, degrading to rule_fallback."""
        tmpl = load_prompt(self.extract_prompt_name)
        canonical_input = canonicalize_extract_input(
            text=text,
            explicit_valid_from=explicit_valid_from,
            explicit_context=explicit_context,
        )
        cache_key = compute_replay_key(
            stage="extract",
            prompt_version=tmpl.prompt_version,
            canonical_input=canonical_input,
        )
        if self.replay_mode:
            claim, entry = self._replay_lookup_validated(
                task="extract",
                prompt_version=tmpl.prompt_version,
                cache_key=cache_key,
                schema_cls=ExtractedClaim,
                input_summary=text[:100],
                case_id=case_id,
                sequence_id=sequence_id,
            )
            return ExtractionOutput(
                claim=claim,
                engine="llm",
                provider=entry.provider,
                model_version=entry.model,
                prompt_version=tmpl.prompt_version,
                token_usage=dict(entry.token_usage),
                latency_ms=0,
                failover_notices=[],
            )

        safe_input = escape_xml_delimiters(text)
        sys_msg, user_msg = tmpl.render(
            explicit_context=json.dumps(explicit_context or {}, sort_keys=True),
            explicit_valid_from=explicit_valid_from or "none",
            untrusted_input=safe_input,
        )

        outcome, provider_events = self._invoke_validated(
            task="extract",
            prompt_version=tmpl.prompt_version,
            system_prompt=sys_msg,
            user_prompt=user_msg,
            schema_cls=ExtractedClaim,
            case_id=case_id,
            sequence_id=sequence_id,
        )
        cap = int(self.settings.MEMORYMESH_DAILY_LLM_CALL_CAP)
        if outcome is not None:
            claim, cfg, val_tag, call_lat_ms, usage, raw_llm_output = outcome
            if self.record_mode:
                self.replay_store.save_entry(
                    cache_key=cache_key,
                    stage="extract",
                    prompt_version=tmpl.prompt_version,
                    provider=cfg.name,
                    model=cfg.model,
                    raw_output=raw_llm_output,
                    token_usage=usage,
                    validation_status=val_tag,
                    input_preview=text,
                    secrets=self._collect_known_secrets(),
                )
            notices = self._format_failover_notices(
                provider_events,
                used_target=cfg.name,
                daily_cap=cap,
            )
            return ExtractionOutput(
                claim=claim,
                engine="llm",
                provider=cfg.name,
                model_version=cfg.model,
                prompt_version=tmpl.prompt_version,
                token_usage=usage,
                latency_ms=call_lat_ms,
                failover_notices=notices,
            )

        fallback_claim = self._rule_extractor.extract(
            text,
            explicit_valid_from=explicit_valid_from,
            explicit_context=explicit_context,
        )
        fallback_notices = self._format_failover_notices(
            provider_events,
            used_target="rule_fallback",
            daily_cap=cap,
        )
        self._record_call(
            CallLogEntry(
                timestamp=utc_now_iso(),
                run_id=self.run_id,
                case_id=case_id,
                sequence_id=sequence_id,
                task="extract",
                provider="none",
                model=self._rule_extractor.model_version,
                prompt_version="none",
                attempt_number=1,
                status="rule_fallback",
                validation_status="fallback",
                latency_ms=0,
                token_usage={},
                cooldown_applied_seconds=0.0,
                raw_output=None,
                error_detail=(
                    fallback_notices[0]
                    if fallback_notices
                    else "All enabled providers failed or in cooldown."
                ),
            )
        )
        return ExtractionOutput(
            claim=fallback_claim,
            engine="rule_fallback",
            provider="none",
            model_version=self._rule_extractor.model_version,
            prompt_version="none",
            token_usage={},
            failover_notices=fallback_notices,
        )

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
        """Propose conflict decision via failover chain, degrading to rule_fallback."""
        has_ready_provider = any(
            not self.is_in_cooldown(cfg.name) for cfg, _ in self._get_candidate_providers()
        )
        if (
            not candidates
            and self.skip_decide_when_no_candidates
            and (has_ready_provider or self.replay_mode)
            and not self.is_daily_cap_reached()
        ):
            proposal = ConflictDecisionProposal(
                decision="COEXIST",
                target_memory_ids=[],
                relation_type=None,
                reason="No related candidate memories retrieved; storing as net-new fact.",
                confidence=0.9,
                is_novel=True,
                proposed_valid_from=claim.valid_from_text,
            )
            return DecisionOutput(
                proposal=proposal,
                engine="policy_guard",
                provider="none",
                model_version="no_candidate_fastpath",
                prompt_version="none",
                token_usage={},
                validation_status="valid",
            )

        tmpl = load_prompt(self.decide_prompt_name)
        canonical_input, ordered_candidates = canonicalize_decide_input(
            raw_text=raw_text,
            claim=claim,
            source=source,
            candidates=candidates,
        )
        cache_key = compute_replay_key(
            stage="decide",
            prompt_version=tmpl.prompt_version,
            canonical_input=canonical_input,
        )
        if self.replay_mode:
            proposal, entry = self._replay_lookup_validated(
                task="decide",
                prompt_version=tmpl.prompt_version,
                cache_key=cache_key,
                schema_cls=ConflictDecisionProposal,
                input_summary=f"{claim.subject}/{claim.predicate}: {claim.object_value}",
                ordered_candidates=ordered_candidates,
                case_id=case_id,
                sequence_id=sequence_id,
            )
            return DecisionOutput(
                proposal=proposal,
                engine="llm",
                provider=entry.provider,
                model_version=entry.model,
                prompt_version=tmpl.prompt_version,
                token_usage=dict(entry.token_usage),
                latency_ms=0,
                validation_status=entry.validation_status,
                failover_notices=[],
            )

        cand_lines: list[str] = []
        for mem in candidates:
            cand_obj = {
                "id": mem.id,
                "subject": mem.subject_key,
                "predicate": mem.predicate_key,
                "object": escape_xml_delimiters(mem.object_value),
                "context": mem.context_tags,
                "valid_from": mem.valid_from,
                "valid_to": mem.valid_to,
                "status": mem.status,
                "text": escape_xml_delimiters(mem.normalized_claim),
            }
            cand_lines.append(json.dumps(cand_obj, ensure_ascii=False))
        candidates_block = "\n".join(cand_lines) if cand_lines else "(none)"
        claim_payload = {
            "raw_text": escape_xml_delimiters(raw_text),
            "subject": escape_xml_delimiters(claim.subject),
            "predicate": escape_xml_delimiters(claim.predicate),
            "object_value": escape_xml_delimiters(claim.object_value),
            "normalized_claim": escape_xml_delimiters(claim.normalized_claim),
            "context_tags": claim.context_tags,
            "valid_from_text": claim.valid_from_text,
            "date_precision": claim.date_precision,
            "depends_on_subjects": claim.depends_on_subjects,
        }
        sys_msg, user_msg = tmpl.render(
            source_name=escape_xml_delimiters(source.name),
            source_type=source.source_type,
            source_trust=f"{source.trust_score:.2f}",
            untrusted_claim=json.dumps(claim_payload, ensure_ascii=False),
            candidates_block=candidates_block,
        )

        outcome, provider_events = self._invoke_validated(
            task="decide",
            prompt_version=tmpl.prompt_version,
            system_prompt=sys_msg,
            user_prompt=user_msg,
            schema_cls=ConflictDecisionProposal,
            case_id=case_id,
            sequence_id=sequence_id,
        )
        cap = int(self.settings.MEMORYMESH_DAILY_LLM_CALL_CAP)
        if outcome is not None:
            proposal, cfg, val_tag, call_lat_ms, usage, raw_llm_output = outcome
            if self.record_mode:
                self.replay_store.save_entry(
                    cache_key=cache_key,
                    stage="decide",
                    prompt_version=tmpl.prompt_version,
                    provider=cfg.name,
                    model=cfg.model,
                    raw_output=template_candidate_ids(raw_llm_output, ordered_candidates),
                    token_usage=usage,
                    validation_status=val_tag,
                    input_preview=claim.normalized_claim,
                    secrets=self._collect_known_secrets(),
                )
            notices = self._format_failover_notices(
                provider_events,
                used_target=cfg.name,
                daily_cap=cap,
            )
            return DecisionOutput(
                proposal=proposal,
                engine="llm",
                provider=cfg.name,
                model_version=cfg.model,
                prompt_version=tmpl.prompt_version,
                token_usage=usage,
                latency_ms=call_lat_ms,
                validation_status=val_tag,
                failover_notices=notices,
            )

        fallback_proposal = self._rule_decider.decide(
            raw_text=raw_text,
            claim=claim,
            source=source,
            candidates=candidates,
        )
        fallback_notices = self._format_failover_notices(
            provider_events,
            used_target="rule_fallback",
            daily_cap=cap,
        )
        self._record_call(
            CallLogEntry(
                timestamp=utc_now_iso(),
                run_id=self.run_id,
                case_id=case_id,
                sequence_id=sequence_id,
                task="decide",
                provider="none",
                model=self._rule_decider.model_version,
                prompt_version="none",
                attempt_number=1,
                status="rule_fallback",
                validation_status="fallback",
                latency_ms=0,
                token_usage={},
                cooldown_applied_seconds=0.0,
                raw_output=None,
                error_detail=(
                    fallback_notices[0]
                    if fallback_notices
                    else "All enabled providers failed or in cooldown."
                ),
            )
        )
        return DecisionOutput(
            proposal=fallback_proposal,
            engine="rule_fallback",
            provider="none",
            model_version=self._rule_decider.model_version,
            prompt_version="none",
            token_usage={},
            validation_status="fallback",
            failover_notices=fallback_notices,
        )
