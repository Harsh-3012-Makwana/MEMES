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

from memorymesh.config import Settings, get_settings
from memorymesh.db.store import MemoryStore
from memorymesh.engine.pipeline import DecisionOutput, MemoryPipeline
from memorymesh.engine.retrieval import MemoryRetriever
from memorymesh.normalize import canonical_key, normalize_claim_text, normalize_context_tags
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
    """Compact summary row for comparing engines side-by-side."""

    engine_label: str
    overall_accuracy: float
    macro_f1: float
    coexist_non_novel_f1: float
    novel_accuracy: float
    candidate_recall_at_5: float | None
    temporal_query_accuracy: float | None
    p95_latency_ms: float


class EvalReport(BaseModel):
    """Structured evaluation summary across all required metrics and slices."""

    split: str
    engine_requested: str
    provider_requested: str | None
    distractors_seeded: int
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
    slice_accuracy: dict[str, dict[str, Any]]
    comparison_rows: list[BaselineComparisonRow] = Field(default_factory=list)
    failures: list[CasePrediction]
    temporal_failures: list[TemporalOutcome]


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
            predicate_key=canonical_key(dist.predicate_key),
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


def compute_metrics(
    *,
    split: str,
    engine_requested: str,
    provider_requested: str | None,
    distractors_seeded: int = 0,
    predictions: list[CasePrediction],
    temporal_outcomes: list[TemporalOutcome],
    candidate_recall_hits: int,
    candidate_recall_total: int,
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
        distractors_seeded=distractors_seeded,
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
        slice_accuracy=slice_accuracy,
        failures=[p for p in predictions if not p.correct],
        temporal_failures=[t for t in temporal_outcomes if not t.passed],
    )


def _to_comparison_row(label: str, report: EvalReport) -> BaselineComparisonRow:
    all_lats = [
        p95 for stats in report.latency_by_engine_provider.values() for p95 in [stats["p95_ms"]]
    ]
    return BaselineComparisonRow(
        engine_label=label,
        overall_accuracy=report.overall_accuracy,
        macro_f1=report.macro_f1,
        coexist_non_novel_f1=report.coexist_non_novel_metrics.f1,
        novel_accuracy=report.novel_accuracy,
        candidate_recall_at_5=report.candidate_recall_at_5,
        temporal_query_accuracy=report.temporal_query_accuracy,
        p95_latency_ms=max(all_lats) if all_lats else 0.0,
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
) -> EvalReport:
    """Execute evaluation over sequential cases in isolated per-sequence SQLite stores."""
    if engine not in ("rule_baseline", "always_coexist"):
        raise NotImplementedError(
            f"Engine '{engine}' is not implemented yet; use 'rule_baseline' or 'always_coexist'."
        )

    resolved_settings = settings or get_settings()
    resolved_distractors = distractors if distractors is not None else load_distractors()
    grouped: dict[str, list[EvalCase]] = defaultdict(list)
    for case in cases:
        grouped[case.sequence_id].append(case)

    predictions: list[CasePrediction] = []
    temporal_outcomes: list[TemporalOutcome] = []
    recall_hits = 0
    recall_total = 0

    for seq_id, seq_cases in grouped.items():
        ordered_cases = sorted(seq_cases, key=lambda c: c.step)
        with MemoryStore(":memory:") as store:
            _seed_distractors(store, namespace=seq_id, distractors=resolved_distractors)
            decider = AlwaysCoexistDecider() if engine == "always_coexist" else None
            pipeline = MemoryPipeline(store, settings=resolved_settings, decider=decider)
            retriever = MemoryRetriever(store)
            case_to_mem_id: dict[str, str] = {}

            for idx, case in enumerate(ordered_cases):
                ingested_at = f"2026-12-01T10:{idx:02d}:00Z"

                if case.expected_candidate_refs:
                    ext = pipeline.extractor.extract_with_meta(
                        case.text,
                        explicit_valid_from=case.valid_from,
                        explicit_context=case.context_tags,
                    )
                    top5 = store.find_candidates(
                        namespace=seq_id,
                        subject_key=canonical_key(ext.claim.subject),
                        query_text=(
                            f"{ext.claim.subject} {ext.claim.predicate} "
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

                t0 = time.perf_counter_ns()
                resp = pipeline.ingest_text(
                    case.text,
                    namespace=seq_id,
                    source=case.source,
                    valid_from=case.valid_from,
                    context_tags=case.context_tags,
                    ingested_at=ingested_at,
                    mirror_naive=False,
                )
                wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0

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
                        latency_ms=round(wall_ms, 3),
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

    report = compute_metrics(
        split=split,
        engine_requested=engine,
        provider_requested=provider,
        distractors_seeded=len(resolved_distractors),
        predictions=predictions,
        temporal_outcomes=temporal_outcomes,
        candidate_recall_hits=recall_hits,
        candidate_recall_total=recall_total,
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
        report.comparison_rows = [
            _to_comparison_row("always_coexist (trivial)", trivial_report),
            _to_comparison_row(engine, report),
        ]
    else:
        report.comparison_rows = [_to_comparison_row(engine, report)]

    return report


def format_report_markdown(report: EvalReport) -> str:
    """Format evaluation metrics, baseline comparison, confusion matrix, and failures."""
    lines: list[str] = [
        (
            f"# MemoryMesh Eval Report (split={report.split}, engine={report.engine_requested}, "
            f"distractors_per_seq={report.distractors_seeded})"
        ),
        "",
        "## Baseline Comparison",
        (
            "| Engine | Accuracy | Macro-F1 (non-novel COEXIST) | COEXIST (non-novel) F1 "
            "| Novel Acc | Recall@5 | Temporal Acc | p95 Latency (ms) |"
        ),
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for comp_row in report.comparison_rows:
        r5 = (
            f"{comp_row.candidate_recall_at_5:.4f}"
            if comp_row.candidate_recall_at_5 is not None
            else "n/a"
        )
        ta = (
            f"{comp_row.temporal_query_accuracy:.4f}"
            if comp_row.temporal_query_accuracy is not None
            else "n/a"
        )
        lines.append(
            f"| {comp_row.engine_label} | {comp_row.overall_accuracy:.4f} | "
            f"{comp_row.macro_f1:.4f} | {comp_row.coexist_non_novel_f1:.4f} | "
            f"{comp_row.novel_accuracy:.4f} | {r5} | {ta} | {comp_row.p95_latency_ms:.3f} |"
        )

    lines.extend(
        [
            "",
            f"- **Total cases**: {report.total_cases}",
            f"- **Distractor memories seeded per sequence**: {report.distractors_seeded}",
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

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for MemoryMesh evaluation harness."""
    parser = argparse.ArgumentParser(description="Run MemoryMesh evaluation harness.")
    parser.add_argument("--split", choices=["dev", "test"], default="dev")
    parser.add_argument("--engine", default="rule_baseline")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--allow-frozen-test", action="store_true")
    args = parser.parse_args(argv)

    cases = load_eval_cases(args.split, allow_frozen_test=args.allow_frozen_test)
    report = evaluate_cases(
        cases=cases,
        split=args.split,
        engine=args.engine,
        provider=args.provider,
        include_always_coexist=True,
    )
    print(format_report_markdown(report))
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report.model_dump(), indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
