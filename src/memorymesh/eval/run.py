"""Single reproducible evaluation harness for MemoryMesh.

Evaluates decision accuracy, Macro-F1, 4x4 confusion matrix, COEXIST accuracy
restricted to `is_novel=false`, separate `is_novel=true` accuracy, candidate
recall@5 (with ~20 distractor memories seeded), temporal query correctness, and
per-engine/provider latency alongside trivial always-COEXIST and rule_baseline.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from memorymesh.config import ProviderConfig, Settings, get_settings
from memorymesh.db.store import MemoryStore
from memorymesh.engine.pipeline import DecisionOutput, MemoryPipeline
from memorymesh.engine.retrieval import MemoryRetriever
from memorymesh.eval.cache import CachedEvalGateway
from memorymesh.llm.gateway import CallLogEntry, LLMGateway
from memorymesh.normalize import (
    canonical_key,
    canonical_predicate,
    normalize_claim_text,
    normalize_context_tags,
)
from memorymesh.schemas import (
    ConflictDecisionProposal,
    DecisionEventRecord,
    DecisionType,
    ExtractedClaim,
    MemoryRecord,
    QueryMode,
    QueryRequest,
    SourceInput,
)

DECISION_LABELS: tuple[DecisionType, ...] = ("REPLACE", "MODIFY", "COEXIST", "REJECT")
_EVAL_DIR = Path(__file__).resolve().parents[3] / "eval"


class DistractorMemory(BaseModel):
    """Background distractor memory seeded into eval DBs to stress candidate recall@5."""

    id: str
    entity_tokens: list[str]
    subject_key: str
    predicate_key: str
    object_value: str
    text: str
    context_tags: dict[str, str] = Field(default_factory=dict)
    valid_from: str


class TemporalQueryCheck(BaseModel):
    """Single temporal/context retrieval assertion executed after an eval step."""

    id: str
    question: str
    mode: QueryMode = "current"
    as_of: str | None = None
    context_tags: dict[str, str] = Field(default_factory=dict)
    auto_temporal: bool = True
    must_contain: list[str] = Field(default_factory=list)
    must_not_contain: list[str] = Field(default_factory=list)


class EvalCase(BaseModel):
    """Single sequential ingestion benchmark case."""

    id: str
    sequence_id: str
    step: int = Field(ge=1)
    entity_group: str
    entity_tokens: list[str] = Field(default_factory=list)
    text: str
    source: SourceInput
    valid_from: str | None = None
    context_tags: dict[str, str] = Field(default_factory=dict)
    expected_decision: DecisionType
    is_novel: bool
    expected_candidate_refs: list[str] = Field(default_factory=list)
    expected_out_of_order_historical: bool = False
    expected_impacted_refs: list[str] = Field(default_factory=list)
    temporal_queries: list[TemporalQueryCheck] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    difficulty: Literal["easy", "hard"]
    authored_by: Literal["human", "LLM-drafted"]
    verified: bool = False
    reviewed_by: Literal["human"] | None = None
    reason: str


class CasePrediction(BaseModel):
    """Observed evaluation outcome for a single ingestion case."""

    case_id: str
    sequence_id: str
    expected_decision: DecisionType
    predicted_decision: DecisionType
    is_novel: bool
    difficulty: Literal["easy", "hard"]
    tags: list[str]
    engine: str
    provider: str
    model_version: str
    latency_ms: float
    text: str
    expected_reason: str
    actual_reason: str
    out_of_order_ok: bool = True
    impacted_ok: bool = True

    @property
    def correct(self) -> bool:
        return (
            self.expected_decision == self.predicted_decision
            and self.out_of_order_ok
            and self.impacted_ok
        )


class TemporalOutcome(BaseModel):
    """Observed outcome for a temporal/context query check."""

    query_id: str
    case_id: str
    question: str
    passed: bool
    detail: str


class ClassMetrics(BaseModel):
    """Precision, recall, F1, and support for one decision class."""

    precision: float
    recall: float
    f1: float
    support: int


class BaselineComparisonRow(BaseModel):
    """Compact summary row for comparing engines and providers side-by-side."""

    engine_label: str
    cases_evaluated: int = 0
    total_split_cases: int = 0
    overall_accuracy: float
    macro_f1: float
    coexist_non_novel_f1: float
    novel_accuracy: float
    candidate_recall_at_5: float | None
    temporal_query_accuracy: float | None
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    live_calls: int = 0
    fallback_count: int = 0
    error_counts: dict[str, int] = Field(default_factory=dict)
    total_tokens: int = 0
    prompt_versions: str = "none"


class EvalReport(BaseModel):
    """Structured evaluation summary across all required metrics and slices."""

    split: str
    engine_requested: str
    provider_requested: str | None
    model_name: str = "none"
    max_tokens_used: int | None = None
    reasoning_effort_used: str | None = None
    prompt_versions: str = "none"
    distractors_seeded: int
    cases_attempted_total: int = 0
    total_cases: int
    overall_accuracy: float
    macro_f1: float
    macro_f1_all_cases: float
    coexist_non_novel_metrics: ClassMetrics
    per_class: dict[str, ClassMetrics]
    novel_total: int
    novel_correct: int
    novel_accuracy: float
    confusion_matrix: dict[str, dict[str, int]]
    candidate_recall_at_5: float | None
    candidate_recall_hits: int
    candidate_recall_total: int
    temporal_queries_total: int
    temporal_queries_passed: int
    temporal_query_accuracy: float | None
    latency_by_engine_provider: dict[str, dict[str, float]]
    successful_call_latency: dict[str, float] = Field(default_factory=dict)
    slice_accuracy: dict[str, dict[str, Any]]
    fallback_count: int = 0
    cache_hits: int = 0
    live_calls: int = 0
    total_tokens: int = 0
    error_counts: dict[str, int] = Field(default_factory=dict)
    error_details: list[str] = Field(default_factory=list)
    skipped_reason: str | None = None
    comparison_rows: list[BaselineComparisonRow] = Field(default_factory=list)
    failures: list[CasePrediction]
    temporal_failures: list[TemporalOutcome]


class MultiProviderEvalSuiteReport(BaseModel):
    """Combined side-by-side report for baselines plus per-provider LLM evaluations."""

    split: str
    comparison_rows: list[BaselineComparisonRow]
    skipped_providers: dict[str, str]
    provider_reports: list[EvalReport]


class AlwaysCoexistDecider:
    """Trivial majority/append baseline that always predicts COEXIST."""

    def decide_with_meta(
        self,
        *,
        raw_text: str,
        claim: ExtractedClaim,
        source: SourceInput,
        candidates: list[MemoryRecord],
    ) -> DecisionOutput:
        del raw_text, source
        return DecisionOutput(
            proposal=ConflictDecisionProposal(
                decision="COEXIST",
                target_memory_ids=[],
                relation_type=None,
                reason="Trivial always-COEXIST baseline.",
                confidence=0.5,
                is_novel=len(candidates) == 0,
                proposed_valid_from=claim.valid_from_text,
            ),
            engine="rule_baseline",
            provider="always_coexist",
            model_version="trivial-v1",
            prompt_version="none",
            token_usage={},
        )


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_frozen_checksum(test_path: Path, checksum_path: Path) -> None:
    """Verify frozen test set matches its committed SHA-256 checksum."""
    if not checksum_path.exists():
        raise FileNotFoundError(f"Missing frozen test checksum file: {checksum_path}")
    expected_hash = checksum_path.read_text(encoding="utf-8").strip().split()[0]
    actual_hash = sha256_file(test_path)
    if actual_hash != expected_hash:
        raise RuntimeError(
            f"Frozen test checksum mismatch! Expected {expected_hash}, got {actual_hash}."
        )


def load_distractors(eval_dir: Path | None = None) -> list[DistractorMemory]:
    """Load background distractor memories if present."""
    base_dir = eval_dir or _EVAL_DIR
    path = base_dir / "distractors.jsonl"
    if not path.exists():
        return []
    items: list[DistractorMemory] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if stripped:
            items.append(DistractorMemory.model_validate_json(stripped))
    return items


def load_eval_cases(
    split: Literal["dev", "test"],
    *,
    eval_dir: Path | None = None,
    allow_frozen_test: bool = False,
) -> list[EvalCase]:
    """Load dev or frozen test cases, guarding the frozen test set against accidental use."""
    base_dir = eval_dir or _EVAL_DIR
    if split == "test":
        if not allow_frozen_test:
            raise PermissionError(
                "Frozen test set access blocked! Pass --allow-frozen-test ONLY for "
                "final/milestone verification."
            )
        test_path = base_dir / "test.jsonl"
        verify_frozen_checksum(test_path, base_dir / "test.sha256")
        path = test_path
    else:
        path = base_dir / "dev.jsonl"

    cases: list[EvalCase] = []
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            cases.append(EvalCase.model_validate_json(stripped))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Invalid eval case at {path}:{line_no}: {exc}") from exc
    return cases


def find_entity_leakage(dev_cases: list[EvalCase], test_cases: list[EvalCase]) -> list[str]:
    """Return any overlapping entity_group or canonical entity_tokens across dev and test."""
    dev_groups = {canonical_key(c.entity_group) for c in dev_cases}
    test_groups = {canonical_key(c.entity_group) for c in test_cases}
    group_overlap = sorted(g for g in dev_groups.intersection(test_groups) if g != "unknown")

    dev_tokens = {canonical_key(tok) for c in dev_cases for tok in c.entity_tokens}
    test_tokens = {canonical_key(tok) for c in test_cases for tok in c.entity_tokens}
    token_overlap = sorted(t for t in dev_tokens.intersection(test_tokens) if t != "unknown")

    leaks: list[str] = []
    for g in group_overlap:
        leaks.append(f"entity_group:{g}")
    for t in token_overlap:
        leaks.append(f"entity_token:{t}")
    return leaks


def find_distractor_overlap(
    cases: list[EvalCase],
    distractors: list[DistractorMemory],
) -> list[str]:
    """Verify distractor entity tokens do not collide with eval case entity tokens."""
    case_tokens = {canonical_key(tok) for c in cases for tok in c.entity_tokens}
    dist_tokens = {canonical_key(tok) for d in distractors for tok in d.entity_tokens}
    return sorted(t for t in case_tokens.intersection(dist_tokens) if t != "unknown")


def _seed_distractors(
    store: MemoryStore,
    *,
    namespace: str,
    distractors: list[DistractorMemory],
) -> None:
    if not distractors:
        return
    src = store.ensure_source(
        SourceInput(name="distractor_corpus", source_type="official_doc", trust_score=0.9),
        created_at="2026-12-01T00:00:00Z",
    )
    for idx, dist in enumerate(distractors):
        mem_id = f"mem_{namespace}_{dist.id}"
        evt_id = f"evt_{namespace}_{dist.id}"
        ts = f"2026-12-01T00:{idx:02d}:00Z"
        mem = MemoryRecord(
            id=mem_id,
            namespace=namespace,
            raw_text=dist.text,
            normalized_claim=normalize_claim_text(dist.text),
            subject_key=canonical_key(dist.subject_key),
            predicate_key=canonical_predicate(dist.predicate_key),
            object_value=dist.object_value,
            context_tags=normalize_context_tags(dist.context_tags),
            valid_from=dist.valid_from,
            valid_to=None,
            date_precision="exact",
            ingested_at=ts,
            status="active",
            confidence=0.9,
            source_id=src.id,
            root_memory_id=None,
            extraction_engine="seed",
            extraction_provider="none",
            model_version="seed-v1",
            prompt_version="none",
            created_at=ts,
            updated_at=ts,
        )
        evt = DecisionEventRecord(
            id=evt_id,
            namespace=namespace,
            input_text=dist.text,
            source_id=src.id,
            candidate_ids=[],
            is_novel=True,
            decision="COEXIST",
            resulting_memory_id=mem_id,
            reason="Seeded background distractor memory.",
            decision_engine="rule_baseline",
            provider="none",
            model_version="seed-v1",
            prompt_version="none",
            latency_ms=0,
            token_usage={},
            validation_status="valid",
            created_at=ts,
        )
        store.apply_decision_transaction(
            namespace=namespace,
            new_memory=mem,
            updates=[],
            edges=[],
            decision_event=evt,
        )


def _prf1(tp: int, fp: int, fn: int, support: int) -> ClassMetrics:
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return ClassMetrics(
        precision=round(precision, 4),
        recall=round(recall, 4),
        f1=round(f1, 4),
        support=support,
    )


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, math.ceil(pct * len(sorted_vals)) - 1))
    return round(sorted_vals[idx], 3)


def _summarize_gateway_errors(
    call_history: list[CallLogEntry],
    provider: str | None,
) -> tuple[dict[str, int], list[str]]:
    counts: dict[str, int] = {
        "401": 0,
        "429": 0,
        "bad_json": 0,
        "truncated": 0,
        "timeout": 0,
        "other_http": 0,
    }
    details: list[str] = []
    for entry in call_history:
        if provider is not None and entry.provider != provider:
            continue
        key: str | None = None
        if entry.status == "auth_error":
            key = "401"
        elif entry.status == "rate_limit":
            key = "429"
        elif entry.status in ("invalid_json", "invalid_json_retry"):
            key = "bad_json"
        elif entry.status in ("truncated", "truncated_retry", "empty_response"):
            key = "truncated"
        elif entry.status == "timeout":
            key = "timeout"
        elif entry.status in ("http_error", "network_error", "daily_cap_exceeded"):
            key = "other_http"
        if key is not None:
            counts[key] += 1
            details.append(
                f"{entry.case_id or '?'} [{entry.task}#{entry.attempt_number}] "
                f"{entry.status}: {entry.error_detail or 'error'}"
            )
    return counts, details


def _sleep_for_provider(provider_name: str, base_sleep: float) -> float:
    if base_sleep <= 0.0:
        return 0.0
    floors = {
        "groq": 6.0,
        "nvidia_nim": 3.0,
        "gemini": 4.5,
        "openrouter": 3.2,
        "mistral": 1.5,
    }
    return max(base_sleep, floors.get(provider_name, 1.5))


def compute_metrics(
    *,
    split: str,
    engine_requested: str,
    provider_requested: str | None,
    model_name: str = "none",
    max_tokens_used: int | None = None,
    reasoning_effort_used: str | None = None,
    prompt_versions: str = "none",
    distractors_seeded: int = 0,
    cases_attempted_total: int | None = None,
    predictions: list[CasePrediction],
    temporal_outcomes: list[TemporalOutcome],
    candidate_recall_hits: int,
    candidate_recall_total: int,
    fallback_count: int = 0,
    cache_hits: int = 0,
    live_calls: int = 0,
    total_tokens: int = 0,
    successful_call_latencies_ms: list[float] | None = None,
    error_counts: dict[str, int] | None = None,
    error_details: list[str] | None = None,
    skipped_reason: str | None = None,
) -> EvalReport:
    """Compute exact aggregate, per-class, is_novel-separated, and slice metrics."""
    total = len(predictions)
    overall_acc = (sum(1 for p in predictions if p.correct) / total) if total > 0 else 0.0

    confusion: dict[str, dict[str, int]] = {
        t: {p: 0 for p in DECISION_LABELS} for t in DECISION_LABELS
    }
    for pred in predictions:
        confusion[pred.expected_decision][pred.predicted_decision] += 1

    per_class_all: dict[str, ClassMetrics] = {}
    for label in DECISION_LABELS:
        tp = confusion[label][label]
        fp = sum(confusion[other][label] for other in DECISION_LABELS if other != label)
        fn = sum(confusion[label][other] for other in DECISION_LABELS if other != label)
        support = sum(confusion[label].values())
        per_class_all[label] = _prf1(tp, fp, fn, support)

    non_novel = [p for p in predictions if not p.is_novel]
    co_tp = sum(
        1
        for p in non_novel
        if p.expected_decision == "COEXIST" and p.predicted_decision == "COEXIST"
    )
    co_fp = sum(
        1
        for p in non_novel
        if p.expected_decision != "COEXIST" and p.predicted_decision == "COEXIST"
    )
    co_fn = sum(
        1
        for p in non_novel
        if p.expected_decision == "COEXIST" and p.predicted_decision != "COEXIST"
    )
    co_support = sum(1 for p in non_novel if p.expected_decision == "COEXIST")
    coexist_non_novel = _prf1(co_tp, co_fp, co_fn, co_support)

    per_class_primary: dict[str, ClassMetrics] = {
        "REPLACE": per_class_all["REPLACE"],
        "MODIFY": per_class_all["MODIFY"],
        "COEXIST": coexist_non_novel,
        "REJECT": per_class_all["REJECT"],
    }
    macro_f1 = round(sum(m.f1 for m in per_class_primary.values()) / len(DECISION_LABELS), 4)
    macro_f1_all = round(sum(m.f1 for m in per_class_all.values()) / len(DECISION_LABELS), 4)

    novel_cases = [p for p in predictions if p.is_novel]
    novel_total = len(novel_cases)
    novel_correct = sum(1 for p in novel_cases if p.correct)
    novel_acc = round(novel_correct / novel_total, 4) if novel_total > 0 else 0.0

    recall_at_5 = (
        round(candidate_recall_hits / candidate_recall_total, 4)
        if candidate_recall_total > 0
        else None
    )

    tq_total = len(temporal_outcomes)
    tq_passed = sum(1 for t in temporal_outcomes if t.passed)
    tq_acc = round(tq_passed / tq_total, 4) if tq_total > 0 else None

    lat_groups: dict[str, list[float]] = defaultdict(list)
    for pred in predictions:
        key = f"{pred.engine}:{pred.provider}"
        lat_groups[key].append(pred.latency_ms)

    latency_summary: dict[str, dict[str, float]] = {}
    for key, vals in sorted(lat_groups.items()):
        ordered = sorted(vals)
        latency_summary[key] = {
            "count": float(len(ordered)),
            "mean_ms": round(sum(ordered) / len(ordered), 3),
            "p50_ms": _percentile(ordered, 0.50),
            "p95_ms": _percentile(ordered, 0.95),
        }

    successful_call_summary: dict[str, float] = {}
    if successful_call_latencies_ms:
        ordered_calls = sorted(successful_call_latencies_ms)
        successful_call_summary = {
            "count": float(len(ordered_calls)),
            "mean_ms": round(sum(ordered_calls) / len(ordered_calls), 3),
            "p50_ms": _percentile(ordered_calls, 0.50),
            "p95_ms": _percentile(ordered_calls, 0.95),
        }
        prov_tag = f"llm:{provider_requested or 'chain'} [successful_calls]"
        latency_summary[prov_tag] = dict(successful_call_summary)

    slice_buckets: dict[str, list[CasePrediction]] = defaultdict(list)
    for pred in predictions:
        slice_buckets[f"difficulty:{pred.difficulty}"].append(pred)
        slice_buckets[f"is_novel:{str(pred.is_novel).lower()}"].append(pred)
        for tag in pred.tags:
            slice_buckets[f"tag:{tag}"].append(pred)

    slice_accuracy: dict[str, dict[str, Any]] = {}
    for slice_name, items in sorted(slice_buckets.items()):
        correct_count = sum(1 for i in items if i.correct)
        slice_accuracy[slice_name] = {
            "total": len(items),
            "correct": correct_count,
            "accuracy": round(correct_count / len(items), 4),
        }

    return EvalReport(
        split=split,
        engine_requested=engine_requested,
        provider_requested=provider_requested,
        model_name=model_name,
        max_tokens_used=max_tokens_used,
        reasoning_effort_used=reasoning_effort_used,
        prompt_versions=prompt_versions,
        distractors_seeded=distractors_seeded,
        cases_attempted_total=cases_attempted_total if cases_attempted_total is not None else total,
        total_cases=total,
        overall_accuracy=round(overall_acc, 4),
        macro_f1=macro_f1,
        macro_f1_all_cases=macro_f1_all,
        coexist_non_novel_metrics=coexist_non_novel,
        per_class=per_class_primary,
        novel_total=novel_total,
        novel_correct=novel_correct,
        novel_accuracy=novel_acc,
        confusion_matrix=confusion,
        candidate_recall_at_5=recall_at_5,
        candidate_recall_hits=candidate_recall_hits,
        candidate_recall_total=candidate_recall_total,
        temporal_queries_total=tq_total,
        temporal_queries_passed=tq_passed,
        temporal_query_accuracy=tq_acc,
        latency_by_engine_provider=latency_summary,
        successful_call_latency=successful_call_summary,
        slice_accuracy=slice_accuracy,
        fallback_count=fallback_count,
        cache_hits=cache_hits,
        live_calls=live_calls,
        total_tokens=total_tokens,
        error_counts=error_counts or {},
        error_details=error_details or [],
        skipped_reason=skipped_reason,
        failures=[p for p in predictions if not p.correct],
        temporal_failures=[t for t in temporal_outcomes if not t.passed],
    )


def _to_comparison_row(label: str, report: EvalReport) -> BaselineComparisonRow:
    if report.engine_requested == "llm":
        if report.successful_call_latency:
            p50_val = report.successful_call_latency["p50_ms"]
            p95_val = report.successful_call_latency["p95_ms"]
        else:
            p50_val = 0.0
            p95_val = 0.0
    else:
        p50_vals = [stats["p50_ms"] for stats in report.latency_by_engine_provider.values()]
        p95_vals = [stats["p95_ms"] for stats in report.latency_by_engine_provider.values()]
        p50_val = max(p50_vals) if p50_vals else 0.0
        p95_val = max(p95_vals) if p95_vals else 0.0
    return BaselineComparisonRow(
        engine_label=label,
        cases_evaluated=report.total_cases,
        total_split_cases=report.cases_attempted_total or report.total_cases,
        overall_accuracy=report.overall_accuracy,
        macro_f1=report.macro_f1,
        coexist_non_novel_f1=report.coexist_non_novel_metrics.f1,
        novel_accuracy=report.novel_accuracy,
        candidate_recall_at_5=report.candidate_recall_at_5,
        temporal_query_accuracy=report.temporal_query_accuracy,
        p50_latency_ms=p50_val,
        p95_latency_ms=p95_val,
        live_calls=report.live_calls,
        fallback_count=report.fallback_count,
        error_counts=dict(report.error_counts),
        total_tokens=report.total_tokens,
        prompt_versions=report.prompt_versions,
    )


def evaluate_cases(
    *,
    cases: list[EvalCase],
    split: str,
    engine: str = "rule_baseline",
    provider: str | None = None,
    settings: Settings | None = None,
    distractors: list[DistractorMemory] | None = None,
    include_always_coexist: bool = False,
    gateway: LLMGateway | None = None,
    runs_dir: Path | None = None,
    use_cache: bool = True,
    replay_only: bool = False,
    sleep_seconds: float = 1.5,
    max_live_calls: int | None = None,
    decide_prompt_name: str | None = None,
) -> EvalReport:
    """Execute evaluation over sequential cases in isolated per-sequence SQLite stores."""
    if engine not in ("rule_baseline", "always_coexist", "llm"):
        raise ValueError(
            f"Unknown engine '{engine}'. Choose from: rule_baseline, always_coexist, llm."
        )

    resolved_settings = settings or get_settings()
    resolved_distractors = distractors if distractors is not None else load_distractors()
    resolved_runs_dir = runs_dir or Path(resolved_settings.MEMORYMESH_RUNS_DIR)

    active_gw: LLMGateway | None = None
    cached_gw: CachedEvalGateway | None = None
    model_name = "none"
    max_tokens_used: int | None = None
    reasoning_effort_used: str | None = None
    prompt_versions = "none"
    if engine == "llm":
        active_gw = gateway or LLMGateway(
            settings=resolved_settings,
            preferred_provider=provider,
            allow_failover=(provider is None),
            decide_prompt_name=decide_prompt_name,
            runs_dir=resolved_runs_dir,
            run_id=f"eval_{split}_{provider or 'chain'}",
        )
        prov_label = provider or "failover_chain"
        if provider is not None:
            matched = [p for p in resolved_settings.get_provider_registry() if p.name == provider]
            if matched:
                model_name = matched[0].model or "unset"
                max_tokens_used = matched[0].max_tokens
                reasoning_effort_used = matched[0].reasoning_effort
            else:
                model_name = "unset"
        else:
            model_name = "priority_chain"
        prompt_versions = f"{active_gw.extract_prompt_name}+{active_gw.decide_prompt_name}"
        cached_gw = CachedEvalGateway(
            gateway=active_gw,
            split=split,
            provider_name=prov_label,
            model_name=model_name,
            runs_dir=resolved_runs_dir,
            use_cache=use_cache,
            replay_only=replay_only,
            sleep_seconds=sleep_seconds,
            max_live_calls=max_live_calls,
        )

    grouped: dict[str, list[EvalCase]] = defaultdict(list)
    for case in cases:
        grouped[case.sequence_id].append(case)

    predictions: list[CasePrediction] = []
    temporal_outcomes: list[TemporalOutcome] = []
    recall_hits = 0
    recall_total = 0

    for seq_id, seq_cases in grouped.items():
        if cached_gw is not None and cached_gw.abort_reason is not None:
            break
        ordered_cases = sorted(seq_cases, key=lambda c: c.step)
        with MemoryStore(":memory:") as store:
            _seed_distractors(store, namespace=seq_id, distractors=resolved_distractors)
            decider = AlwaysCoexistDecider() if engine == "always_coexist" else None
            pipeline = MemoryPipeline(
                store,
                settings=resolved_settings,
                extractor=cached_gw,
                decider=cached_gw or decider,
            )
            retriever = MemoryRetriever(store)
            case_to_mem_id: dict[str, str] = {}

            for idx, case in enumerate(ordered_cases):
                if cached_gw is not None:
                    if cached_gw.abort_reason is not None:
                        break
                    needed_calls = 2 if (case.expected_candidate_refs or idx > 0) else 1
                    http_used = cached_gw.http_request_count()
                    if cached_gw.max_live_calls is not None and (
                        cached_gw.live_calls + needed_calls > cached_gw.max_live_calls
                        or http_used + needed_calls > cached_gw.max_live_calls
                    ):
                        cached_gw.abort_reason = (
                            f"partial_budget_reached (steps={cached_gw.live_calls}, "
                            f"http_requests={http_used}, cap={cached_gw.max_live_calls})"
                        )
                        break

                ingested_at = f"2026-12-01T10:{idx:02d}:00Z"
                if cached_gw is not None:
                    cached_gw.begin_case()
                case_t0 = time.perf_counter_ns()

                if case.expected_candidate_refs:
                    ext = pipeline.extractor.extract_with_meta(
                        case.text,
                        explicit_valid_from=case.valid_from,
                        explicit_context=case.context_tags,
                    )
                    if cached_gw is not None and cached_gw.abort_reason is not None:
                        break
                    pred_key = canonical_predicate(ext.claim.predicate)
                    top5 = store.find_candidates(
                        namespace=seq_id,
                        subject_key=canonical_key(ext.claim.subject),
                        query_text=(
                            f"{ext.claim.subject} {ext.claim.predicate} {pred_key} "
                            f"{ext.claim.object_value} {case.text}"
                        ),
                        limit=5,
                        include_inactive=True,
                    )
                    top5_ids = {m.id for m in top5}
                    for ref_case_id in case.expected_candidate_refs:
                        recall_total += 1
                        expected_mem_id = case_to_mem_id.get(ref_case_id)
                        if expected_mem_id is not None and expected_mem_id in top5_ids:
                            recall_hits += 1

                ingest_t0 = time.perf_counter_ns()
                resp = pipeline.ingest_text(
                    case.text,
                    namespace=seq_id,
                    source=case.source,
                    valid_from=case.valid_from,
                    context_tags=case.context_tags,
                    ingested_at=ingested_at,
                    mirror_naive=False,
                    case_id=case.id,
                    sequence_id=seq_id,
                )
                case_wall_ms = (time.perf_counter_ns() - case_t0) / 1_000_000.0
                ingest_wall_ms = (time.perf_counter_ns() - ingest_t0) / 1_000_000.0
                clean_latency_ms = (
                    cached_gw.compute_case_latency_ms(case_wall_ms)
                    if cached_gw is not None
                    else round(ingest_wall_ms, 3)
                )

                if (
                    cached_gw is not None
                    and cached_gw.abort_reason is not None
                    and resp.decision_event.decision_engine == "rule_fallback"
                ):
                    break

                if resp.memory is not None:
                    case_to_mem_id[case.id] = resp.memory.id

                out_of_order_ok = True
                if case.expected_out_of_order_historical:
                    out_of_order_ok = (
                        resp.memory is not None
                        and resp.memory.status == "superseded"
                        and resp.memory.valid_to is not None
                        and len(resp.affected_memories) == 0
                    )

                impacted_ok = True
                if case.expected_impacted_refs:
                    observed_impacted = {m.id for m in resp.impacted_dependents}
                    expected_impacted = {
                        case_to_mem_id[ref]
                        for ref in case.expected_impacted_refs
                        if ref in case_to_mem_id
                    }
                    impacted_ok = expected_impacted.issubset(observed_impacted)

                predictions.append(
                    CasePrediction(
                        case_id=case.id,
                        sequence_id=seq_id,
                        expected_decision=case.expected_decision,
                        predicted_decision=resp.decision_event.decision,
                        is_novel=case.is_novel,
                        difficulty=case.difficulty,
                        tags=case.tags,
                        engine=resp.decision_event.decision_engine,
                        provider=resp.decision_event.provider,
                        model_version=resp.decision_event.model_version,
                        latency_ms=clean_latency_ms,
                        text=case.text,
                        expected_reason=case.reason,
                        actual_reason=resp.decision_event.reason,
                        out_of_order_ok=out_of_order_ok,
                        impacted_ok=impacted_ok,
                    )
                )

                for tq in case.temporal_queries:
                    q_resp = retriever.query(
                        QueryRequest(
                            query=tq.question,
                            namespace=seq_id,
                            mode=tq.mode,
                            as_of=tq.as_of,
                            context_tags=tq.context_tags,
                            limit=5,
                        ),
                        auto_temporal=tq.auto_temporal,
                    )
                    combined = " | ".join(
                        f"{item.memory.raw_text} {item.memory.normalized_claim}"
                        for item in q_resp.results
                    ).lower()
                    missing = [s for s in tq.must_contain if s.lower() not in combined]
                    forbidden = [s for s in tq.must_not_contain if s.lower() in combined]
                    passed = len(q_resp.results) > 0 and not missing and not forbidden
                    detail = (
                        "OK"
                        if passed
                        else (
                            f"results={len(q_resp.results)}, missing={missing}, "
                            f"forbidden={forbidden}"
                        )
                    )
                    temporal_outcomes.append(
                        TemporalOutcome(
                            query_id=tq.id,
                            case_id=case.id,
                            question=tq.question,
                            passed=passed,
                            detail=detail,
                        )
                    )

    stats = cached_gw.stats() if cached_gw is not None else None
    err_counts, err_details = (
        _summarize_gateway_errors(active_gw.call_history, provider)
        if active_gw is not None
        else ({}, [])
    )
    report = compute_metrics(
        split=split,
        engine_requested=engine,
        provider_requested=provider,
        model_name=model_name,
        max_tokens_used=max_tokens_used,
        reasoning_effort_used=reasoning_effort_used,
        prompt_versions=prompt_versions,
        distractors_seeded=len(resolved_distractors),
        cases_attempted_total=len(cases),
        predictions=predictions,
        temporal_outcomes=temporal_outcomes,
        candidate_recall_hits=recall_hits,
        candidate_recall_total=recall_total,
        fallback_count=stats.fallback_count if stats else 0,
        cache_hits=stats.cache_hits if stats else 0,
        live_calls=stats.live_calls if stats else 0,
        total_tokens=stats.total_tokens if stats else 0,
        successful_call_latencies_ms=(
            list(cached_gw.successful_call_latencies_ms) if cached_gw is not None else None
        ),
        error_counts=err_counts,
        error_details=err_details,
        skipped_reason=cached_gw.abort_reason if cached_gw else None,
    )

    label = (
        f"llm:{provider} ({model_name})"
        if engine == "llm" and provider
        else ("llm:chain" if engine == "llm" else engine)
    )
    if include_always_coexist and engine != "always_coexist":
        trivial_report = evaluate_cases(
            cases=cases,
            split=split,
            engine="always_coexist",
            settings=resolved_settings,
            distractors=resolved_distractors,
            include_always_coexist=False,
        )
        rows = [_to_comparison_row("always_coexist (trivial)", trivial_report)]
        if engine == "llm":
            rule_report = evaluate_cases(
                cases=cases,
                split=split,
                engine="rule_baseline",
                settings=resolved_settings,
                distractors=resolved_distractors,
                include_always_coexist=False,
            )
            rows.append(_to_comparison_row("rule_baseline", rule_report))
        rows.append(_to_comparison_row(label, report))
        report.comparison_rows = rows
    else:
        report.comparison_rows = [_to_comparison_row(label, report)]

    return report


def _check_provider_eligibility(cfg: ProviderConfig, settings: Settings) -> tuple[bool, str | None]:
    if cfg.retired:
        return False, cfg.rate_limit_note or "retired in config"
    if not cfg.enabled:
        return False, "disabled in config/.env"
    if not cfg.model.strip():
        return False, "model unset in config/.env"
    if settings.get_secret_value(cfg.api_key_env_var) is None:
        return False, f"API key ({cfg.api_key_env_var}) absent"
    return True, None


def evaluate_multi_provider_suite(
    *,
    cases: list[EvalCase],
    split: str,
    providers: list[str] | None = None,
    settings: Settings | None = None,
    distractors: list[DistractorMemory] | None = None,
    runs_dir: Path | None = None,
    use_cache: bool = True,
    replay_only: bool = False,
    sleep_seconds: float = 1.5,
    openrouter_max_calls: int | None = 44,
    decide_prompt_name: str | None = None,
) -> MultiProviderEvalSuiteReport:
    """Evaluate always_coexist, rule_baseline, and each configured provider sequentially."""
    resolved_settings = settings or get_settings()
    resolved_distractors = distractors if distractors is not None else load_distractors()

    trivial = evaluate_cases(
        cases=cases,
        split=split,
        engine="always_coexist",
        settings=resolved_settings,
        distractors=resolved_distractors,
        include_always_coexist=False,
    )
    rule = evaluate_cases(
        cases=cases,
        split=split,
        engine="rule_baseline",
        settings=resolved_settings,
        distractors=resolved_distractors,
        include_always_coexist=False,
    )
    rows: list[BaselineComparisonRow] = [
        _to_comparison_row("always_coexist (trivial)", trivial),
        _to_comparison_row("rule_baseline", rule),
    ]

    full_registry = resolved_settings.get_provider_registry()
    skipped: dict[str, str] = {}
    if providers:
        by_name = {p.name: p for p in full_registry}
        registry: list[ProviderConfig] = []
        for pname in providers:
            if pname in by_name:
                registry.append(by_name[pname])
            else:
                skipped[pname] = "unknown provider name"
    else:
        registry = full_registry

    provider_reports: list[EvalReport] = []

    for cfg in registry:
        eligible, reason = _check_provider_eligibility(cfg, resolved_settings)
        if not eligible:
            skipped[cfg.name] = reason or "ineligible"
            continue

        prov_sleep = _sleep_for_provider(cfg.name, sleep_seconds)
        prov_cap = (
            openrouter_max_calls
            if (cfg.name == "openrouter" and openrouter_max_calls and openrouter_max_calls > 0)
            else None
        )
        rep = evaluate_cases(
            cases=cases,
            split=split,
            engine="llm",
            provider=cfg.name,
            settings=resolved_settings,
            distractors=resolved_distractors,
            include_always_coexist=False,
            runs_dir=runs_dir,
            use_cache=use_cache,
            replay_only=replay_only,
            sleep_seconds=prov_sleep,
            max_live_calls=prov_cap,
            decide_prompt_name=decide_prompt_name,
        )
        if rep.total_cases == 0 and rep.skipped_reason is not None:
            skipped[cfg.name] = (
                f"rejected during run ({rep.skipped_reason}) | errors={rep.error_counts}"
            )
            continue
        provider_reports.append(rep)
        row_label = (
            f"llm:{cfg.name} ({cfg.model}) [partial {rep.total_cases}/{len(cases)}]"
            if rep.skipped_reason is not None
            else f"llm:{cfg.name} ({cfg.model})"
        )
        rows.append(_to_comparison_row(row_label, rep))

    return MultiProviderEvalSuiteReport(
        split=split,
        comparison_rows=rows,
        skipped_providers=skipped,
        provider_reports=provider_reports,
    )


def _format_comparison_table(rows: list[BaselineComparisonRow]) -> list[str]:
    lines = [
        "## Engine & Provider Comparison",
        (
            "| Engine / Provider | Cases | Accuracy | Macro-F1 (non-novel) | COEXIST F1 "
            "| Novel Acc | Recall@5 | Temporal Acc | p50 (ms) | p95 (ms) | Live Calls | Fallbacks "
            "| Err (401/429/JSON/Trunc) | Tokens | Prompts |"
        ),
        (
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | "
            "---: | ---: | :---: | ---: | :--- |"
        ),
    ]
    for r in rows:
        r5 = f"{r.candidate_recall_at_5:.4f}" if r.candidate_recall_at_5 is not None else "n/a"
        ta = f"{r.temporal_query_accuracy:.4f}" if r.temporal_query_accuracy is not None else "n/a"
        is_empty_llm = (
            r.engine_label.startswith("llm:")
            and r.p50_latency_ms == 0.0
            and r.p95_latency_ms == 0.0
        )
        if is_empty_llm:
            p50_cell = "n/a"
            p95_cell = "n/a"
        else:
            p50_cell = f"{r.p50_latency_ms:.1f}"
            p95_cell = f"{r.p95_latency_ms:.1f}"
        ec = r.error_counts
        err_cell = (
            f"{ec.get('401', 0)}/{ec.get('429', 0)}/"
            f"{ec.get('bad_json', 0)}/{ec.get('truncated', 0)}"
        )
        cases_cell = f"{r.cases_evaluated}/{r.total_split_cases or r.cases_evaluated}"
        lines.append(
            f"| {r.engine_label} | {cases_cell} | {r.overall_accuracy:.4f} | {r.macro_f1:.4f} | "
            f"{r.coexist_non_novel_f1:.4f} | {r.novel_accuracy:.4f} | {r5} | {ta} | "
            f"{p50_cell} | {p95_cell} | {r.live_calls} | {r.fallback_count} | "
            f"{err_cell} | {r.total_tokens} | {r.prompt_versions} |"
        )
    return lines


def format_report_markdown(report: EvalReport) -> str:
    """Format single-engine evaluation metrics, confusion matrix, and failures."""
    prov = report.provider_requested or "none"
    cfg_note = (
        f"max_tokens={report.max_tokens_used}, reasoning_effort={report.reasoning_effort_used}"
        if report.max_tokens_used is not None
        else "deterministic"
    )
    total_cases_attempted = report.cases_attempted_total or report.total_cases
    lines: list[str] = [
        (
            f"# MemoryMesh Eval Report (split={report.split}, engine={report.engine_requested}, "
            f"provider={prov}, model={report.model_name}, distractors={report.distractors_seeded})"
        ),
        "",
        *_format_comparison_table(report.comparison_rows),
        "",
        f"- **Cases completed**: {report.total_cases}/{total_cases_attempted}",
        f"- **Model config**: {cfg_note}",
        f"- **Prompt versions**: {report.prompt_versions}",
        f"- **Overall accuracy**: {report.overall_accuracy:.4f}",
        f"- **Macro-F1 (COEXIST on `is_novel=false` only)**: {report.macro_f1:.4f}",
        f"- **Macro-F1 (all cases)**: {report.macro_f1_all_cases:.4f}",
        (
            f"- **Novel-fact accuracy (`is_novel=true`)**: "
            f"{report.novel_correct}/{report.novel_total} ({report.novel_accuracy:.4f})"
        ),
        (
            f"- **Candidate recall@5**: {report.candidate_recall_hits}/"
            f"{report.candidate_recall_total} ({report.candidate_recall_at_5})"
        ),
        (
            f"- **Temporal query correctness**: {report.temporal_queries_passed}/"
            f"{report.temporal_queries_total} ({report.temporal_query_accuracy})"
        ),
        (
            f"- **Live Calls / Cache Hits / Fallbacks / Tokens**: "
            f"{report.live_calls} / {report.cache_hits} / {report.fallback_count} / "
            f"{report.total_tokens}"
        ),
        (
            f"- **Error counts**: 401={report.error_counts.get('401', 0)}, "
            f"429={report.error_counts.get('429', 0)}, "
            f"bad_json={report.error_counts.get('bad_json', 0)}, "
            f"truncated={report.error_counts.get('truncated', 0)}, "
            f"timeout={report.error_counts.get('timeout', 0)}, "
            f"other={report.error_counts.get('other_http', 0)}"
        ),
    ]
    if report.successful_call_latency:
        sc = report.successful_call_latency
        lines.append(
            f"- **Successful API call latency (excl. sleeps & rate-limit waits)**: "
            f"n={int(sc['count'])}, mean={sc['mean_ms']:.1f}ms, "
            f"p50={sc['p50_ms']:.1f}ms, p95={sc['p95_ms']:.1f}ms"
        )
    if report.skipped_reason:
        lines.append(f"- **Partial / Stop reason**: {report.skipped_reason}")
    lines.extend(
        [
            "",
            "## Per-Class Metrics (COEXIST scored on `is_novel=false` only)",
            "| Class | Precision | Recall | F1 | Support |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    for label in DECISION_LABELS:
        m = report.per_class[label]
        label_note = "COEXIST (non-novel)" if label == "COEXIST" else label
        lines.append(
            f"| {label_note} | {m.precision:.4f} | {m.recall:.4f} | {m.f1:.4f} | {m.support} |"
        )

    lines.extend(
        [
            "",
            "## 4x4 Confusion Matrix (Rows = True, Cols = Predicted)",
            "| True \\ Pred | REPLACE | MODIFY | COEXIST | REJECT |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    for t_lbl in DECISION_LABELS:
        row = report.confusion_matrix[t_lbl]
        lines.append(
            f"| {t_lbl} | {row['REPLACE']} | {row['MODIFY']} | {row['COEXIST']} | {row['REJECT']} |"
        )

    lines.extend(
        [
            "",
            "## Latency by Engine & Provider",
            "| Engine:Provider | Count | Mean (ms) | p50 (ms) | p95 (ms) |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    for ep, stats in report.latency_by_engine_provider.items():
        lines.append(
            f"| {ep} | {int(stats['count'])} | {stats['mean_ms']:.3f} | "
            f"{stats['p50_ms']:.3f} | {stats['p95_ms']:.3f} |"
        )

    lines.extend(
        [
            "",
            "## Slice Accuracy",
            "| Slice | Correct / Total | Accuracy |",
            "| :--- | ---: | ---: |",
        ]
    )
    for s_name, s_stats in report.slice_accuracy.items():
        lines.append(
            f"| {s_name} | {s_stats['correct']}/{s_stats['total']} | {s_stats['accuracy']:.4f} |"
        )

    if report.failures:
        lines.extend(["", f"## Failing Ingestion Cases ({len(report.failures)})"])
        for f in report.failures:
            lines.append(
                f"- **{f.case_id}** [{f.difficulty}] expected={f.expected_decision}, "
                f"pred={f.predicted_decision}, is_novel={f.is_novel}, "
                f"ooo_ok={f.out_of_order_ok}, imp_ok={f.impacted_ok} | "
                f"text={f.text!r} | actual_reason={f.actual_reason}"
            )

    if report.temporal_failures:
        lines.extend(["", f"## Failing Temporal Queries ({len(report.temporal_failures)})"])
        for tf in report.temporal_failures:
            lines.append(f"- **{tf.query_id}** (case={tf.case_id}): {tf.question!r} -> {tf.detail}")

    if report.error_details:
        lines.extend(["", f"## Provider Errors Logged ({len(report.error_details)})"])
        for err_line in report.error_details:
            lines.append(f"- {err_line}")

    return "\n".join(lines)


def format_suite_report_markdown(suite: MultiProviderEvalSuiteReport) -> str:
    """Format multi-provider comparison report including skipped providers and failures."""
    lines: list[str] = [
        f"# MemoryMesh Multi-Provider Eval Suite (split={suite.split})",
        "",
        *_format_comparison_table(suite.comparison_rows),
        "",
    ]
    if suite.skipped_providers:
        lines.append("## Skipped / Rejected Providers")
        for pname, reason in suite.skipped_providers.items():
            lines.append(f"- **{pname}**: {reason}")
        lines.append("")

    for rep in suite.provider_reports:
        lines.append(f"---\n\n{format_report_markdown(rep)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for MemoryMesh evaluation harness."""
    parser = argparse.ArgumentParser(description="Run MemoryMesh evaluation harness.")
    parser.add_argument("--split", choices=["dev", "test"], default="dev")
    parser.add_argument(
        "--engine",
        choices=["rule_baseline", "always_coexist", "llm"],
        default="rule_baseline",
    )
    parser.add_argument("--provider", default=None, help="Single provider name for --engine llm.")
    parser.add_argument(
        "--providers",
        default=None,
        help="Comma-separated provider names for multi-provider --engine llm suite.",
    )
    parser.add_argument("--sleep-seconds", type=float, default=1.5)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument(
        "--openrouter-max-calls",
        type=int,
        default=44,
        help="Max live API calls for OpenRouter (~50 RPD free cap; <=0 disables).",
    )
    parser.add_argument(
        "--decide-prompt",
        default=None,
        help="Decision prompt version stem under prompts/ (default from config: decide_v2).",
    )
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--replay-only", action="store_true")
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--allow-frozen-test", action="store_true")
    args = parser.parse_args(argv)

    settings = get_settings()
    if args.max_tokens is not None:
        settings = settings.model_copy(
            update={
                "MEMORYMESH_LLM_MAX_TOKENS": args.max_tokens,
                "GEMINI_MAX_TOKENS": args.max_tokens,
                "GROQ_MAX_TOKENS": args.max_tokens,
                "OPENROUTER_MAX_TOKENS": args.max_tokens,
                "MISTRAL_MAX_TOKENS": args.max_tokens,
            }
        )

    cases = load_eval_cases(args.split, allow_frozen_test=args.allow_frozen_test)
    if args.engine == "llm" and args.provider is None:
        provider_list = (
            [p.strip() for p in args.providers.split(",") if p.strip()] if args.providers else None
        )
        suite = evaluate_multi_provider_suite(
            cases=cases,
            split=args.split,
            providers=provider_list,
            settings=settings,
            use_cache=not args.no_cache,
            replay_only=args.replay_only,
            sleep_seconds=args.sleep_seconds,
            openrouter_max_calls=args.openrouter_max_calls,
            decide_prompt_name=args.decide_prompt,
        )
        print(format_suite_report_markdown(suite))
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(suite.model_dump(), indent=2), encoding="utf-8")
        return 0

    report = evaluate_cases(
        cases=cases,
        split=args.split,
        engine=args.engine,
        provider=args.provider,
        settings=settings,
        include_always_coexist=True,
        use_cache=not args.no_cache,
        replay_only=args.replay_only,
        sleep_seconds=args.sleep_seconds,
        decide_prompt_name=args.decide_prompt,
    )
    print(format_report_markdown(report))
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report.model_dump(), indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
