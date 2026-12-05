"""Post-freeze unit tests for naive append-all and last-write-wins baselines."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from memorymesh.eval.run import load_distractors, load_eval_cases

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from eval.baseline_comparison import evaluate_naive_baseline, run_comparison  # noqa: E402


def test_append_all_and_last_write_wins_dev_behavior() -> None:
    """Append-all keeps everything including stale/injected facts; LWW loses history & rejects."""
    cases = load_eval_cases("dev", allow_frozen_test=False)
    distractors = load_distractors()

    append_rep = evaluate_naive_baseline(
        mode="append_all",
        cases=cases,
        split="dev",
        distractors=distractors,
    )
    lww_rep = evaluate_naive_baseline(
        mode="last_write_wins",
        cases=cases,
        split="dev",
        distractors=distractors,
    )

    assert append_rep.total_cases == 40
    assert lww_rep.total_cases == 40
    # policy_guard is bypassed on naive baselines, so REJECT accuracy is 0
    assert append_rep.per_class["REJECT"].recall == 0.0
    assert lww_rep.per_class["REJECT"].recall == 0.0
    assert append_rep.temporal_queries_total == 10
    assert lww_rep.temporal_queries_total == 10
    assert append_rep.temporal_queries_passed == 0
    assert lww_rep.temporal_queries_passed == 0


def test_deterministic_comparison_artifact_matches_script() -> None:
    """Committed baseline_comparison.json stays in sync with deterministic dev/test baselines."""
    json_path = _REPO_ROOT / "eval" / "results" / "baseline_comparison.json"
    assert json_path.exists()
    committed = json.loads(json_path.read_text(encoding="utf-8"))

    fresh = run_comparison(include_llm_replay=False)
    for split in ("dev", "test"):
        committed_by_engine = {row["engine"]: row for row in committed["splits"][split]["systems"]}
        for row in fresh["splits"][split]["systems"]:
            eng = row["engine"]
            assert eng in committed_by_engine
            assert committed_by_engine[eng]["overall_correct"] == row["overall_correct"]
            assert committed_by_engine[eng]["temporal_passed"] == row["temporal_passed"]
            assert committed_by_engine[eng]["categories"] == row["categories"]
