"""Unit tests for evaluation harness metrics, is_novel separation, and split leakage."""

from __future__ import annotations

from pathlib import Path

import pytest

from memorymesh.eval.run import (
    CasePrediction,
    TemporalOutcome,
    compute_metrics,
    evaluate_cases,
    find_distractor_overlap,
    find_entity_leakage,
    load_distractors,
    load_eval_cases,
)


def _pred(
    case_id: str,
    expected: str,
    predicted: str,
    *,
    is_novel: bool,
    difficulty: str = "easy",
    latency_ms: float = 1.0,
) -> CasePrediction:
    return CasePrediction(
        case_id=case_id,
        sequence_id="seq_1",
        expected_decision=expected,  # type: ignore[arg-type]
        predicted_decision=predicted,  # type: ignore[arg-type]
        is_novel=is_novel,
        difficulty=difficulty,  # type: ignore[arg-type]
        tags=["unit"],
        engine="rule_baseline",
        provider="none",
        model_version="rule-v1",
        latency_ms=latency_ms,
        text="sample",
        expected_reason="expected",
        actual_reason="actual",
    )


def test_hand_computed_metrics_and_is_novel_coexist_separation() -> None:
    """Verify exact metrics by hand: COEXIST scored strictly on is_novel=false."""
    # Construct 6 cases:
    # - c1: is_novel=True, COEXIST -> COEXIST (correct novel)
    # - c2: is_novel=True, COEXIST -> COEXIST (correct novel)
    # - c3: is_novel=False, REPLACE -> REPLACE (TP for REPLACE)
    # - c4: is_novel=False, REPLACE -> COEXIST (FN for REPLACE, FP for non-novel COEXIST)
    # - c5: is_novel=False, COEXIST -> COEXIST (TP for non-novel COEXIST)
    # - c6: is_novel=False, REJECT -> REJECT (TP for REJECT)
    preds = [
        _pred("c1", "COEXIST", "COEXIST", is_novel=True, latency_ms=1.0),
        _pred("c2", "COEXIST", "COEXIST", is_novel=True, latency_ms=2.0),
        _pred("c3", "REPLACE", "REPLACE", is_novel=False, latency_ms=3.0),
        _pred("c4", "REPLACE", "COEXIST", is_novel=False, latency_ms=4.0),
        _pred("c5", "COEXIST", "COEXIST", is_novel=False, latency_ms=5.0),
        _pred("c6", "REJECT", "REJECT", is_novel=False, latency_ms=6.0),
    ]
    tqs = [
        TemporalOutcome(query_id="q1", case_id="c3", question="q1", passed=True, detail="OK"),
        TemporalOutcome(query_id="q2", case_id="c4", question="q2", passed=False, detail="miss"),
    ]

    report = compute_metrics(
        split="dev",
        engine_requested="rule_baseline",
        provider_requested=None,
        predictions=preds,
        temporal_outcomes=tqs,
        candidate_recall_hits=3,
        candidate_recall_total=4,
    )

    # Overall accuracy: 5/6
    assert report.overall_accuracy == pytest.approx(5 / 6, abs=1e-4)
    # Novel accuracy: 2/2 = 1.0
    assert report.novel_total == 2
    assert report.novel_correct == 2
    assert report.novel_accuracy == 1.0
    # Non-novel COEXIST: TP=1 (c5), FP=1 (c4), FN=0 => P=0.5, R=1.0, F1=2/3=0.6667
    assert report.coexist_non_novel_metrics.support == 1
    assert report.coexist_non_novel_metrics.precision == pytest.approx(0.5, abs=1e-4)
    assert report.coexist_non_novel_metrics.recall == pytest.approx(1.0, abs=1e-4)
    assert report.coexist_non_novel_metrics.f1 == pytest.approx(2 / 3, abs=1e-4)
    # REPLACE: TP=1, FP=0, FN=1 => P=1.0, R=0.5, F1=2/3=0.6667
    assert report.per_class["REPLACE"].f1 == pytest.approx(2 / 3, abs=1e-4)
    # MODIFY: support=0 => F1=0.0
    assert report.per_class["MODIFY"].f1 == 0.0
    # REJECT: TP=1 => F1=1.0
    assert report.per_class["REJECT"].f1 == 1.0
    # Macro-F1 = (2/3 + 0 + 2/3 + 1) / 4 = 7/12 = 0.5833
    assert report.macro_f1 == pytest.approx(7 / 12, abs=1e-4)
    # Candidate recall@5 and temporal query accuracy
    assert report.candidate_recall_at_5 == 0.75
    assert report.temporal_query_accuracy == 0.5


def test_frozen_test_split_is_blocked_without_explicit_flag() -> None:
    """Eval loader must refuse frozen test split unless explicitly unlocked."""
    with pytest.raises(PermissionError):
        load_eval_cases("test", allow_frozen_test=False)


def test_dev_and_test_splits_have_zero_entity_leakage() -> None:
    """Verify dev, test, and distractors share zero entity groups or subject tokens."""
    eval_dir = Path(__file__).resolve().parents[2] / "eval"
    dev_cases = load_eval_cases("dev", eval_dir=eval_dir)
    test_cases = load_eval_cases("test", eval_dir=eval_dir, allow_frozen_test=True)
    distractors = load_distractors(eval_dir=eval_dir)
    assert len(dev_cases) == 40
    assert len(test_cases) == 20
    assert len(distractors) == 20
    assert find_entity_leakage(dev_cases, test_cases) == []
    assert find_distractor_overlap(dev_cases, distractors) == []
    assert find_distractor_overlap(test_cases, distractors) == []


def test_always_coexist_baseline_comparison_on_dev() -> None:
    """Verify always_coexist trivial row appears alongside rule_baseline."""
    eval_dir = Path(__file__).resolve().parents[2] / "eval"
    dev_cases = load_eval_cases("dev", eval_dir=eval_dir)
    report = evaluate_cases(
        cases=dev_cases[:8],
        split="dev",
        engine="rule_baseline",
        include_always_coexist=True,
    )
    labels = [r.engine_label for r in report.comparison_rows]
    assert labels == ["always_coexist (trivial)", "rule_baseline"]
    assert report.distractors_seeded == 20
