"""Post-freeze naive baseline comparison runner for MemoryMesh.

Added after the `pre-test-freeze` (`bfafdb9`) benchmark. Does NOT modify
existing `memorymesh.eval.run`, `policy.py`, prompts, or frozen eval sets.

Implements two naive baselines on the exact same inputs and temporal questions
as MemoryMesh (with `policy_guard` bypassed so naive behavior is measured
unfiltered):
  - `append_all`: appends every input verbatim (`COEXIST`), returning every
    matching record ever seen on query without temporal/context filtering.
  - `last_write_wins`: overwrites the newest matching entity/slot on each write
    (`REPLACE` on match, `COEXIST` on new slot), discarding older versions and
    ignoring trust, context, modifiers, out-of-order history, and dependencies.

Reproduce:
    uv run python eval/baseline_comparison.py
"""

from __future__ import annotations

import argparse
import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from memorymesh.engine.rules import RuleExtractor
from memorymesh.eval.run import (
    CasePrediction,
    DistractorMemory,
    EvalCase,
    EvalReport,
    TemporalOutcome,
    compute_metrics,
    evaluate_cases,
    load_distractors,
    load_eval_cases,
)
from memorymesh.normalize import canonical_key, tokenize_for_fts

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_JSON_OUT = _REPO_ROOT / "eval" / "results" / "baseline_comparison.json"
_SNAKE_IDENT_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")


@dataclass
class _NaiveEntry:
    """Stored item in a naive append-all or last-write-wins sequence store."""

    item_id: str
    subject_key: str
    snake_tokens: list[str]
    text: str
    query_tokens: set[str] = field(default_factory=set)
    order_index: int = 0


def _extract_snake_identifiers(text: str) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for tok in _SNAKE_IDENT_RE.findall(text.lower()):
        if tok not in seen:
            seen.add(tok)
            ordered.append(tok)
    return ordered


def _evaluate_temporal_outcomes(
    case: EvalCase,
    retrieved_texts_fn: Any,
    outcomes: list[TemporalOutcome],
) -> None:
    for tq in case.temporal_queries:
        matched_texts: list[str] = retrieved_texts_fn(tq.question)
        combined = " | ".join(matched_texts).lower()
        missing = [s for s in tq.must_contain if s.lower() not in combined]
        forbidden = [s for s in tq.must_not_contain if s.lower() in combined]
        passed = len(matched_texts) > 0 and not missing and not forbidden
        detail = (
            "OK"
            if passed
            else f"results={len(matched_texts)}, missing={missing}, forbidden={forbidden}"
        )
        outcomes.append(
            TemporalOutcome(
                query_id=tq.id,
                case_id=case.id,
                question=tq.question,
                passed=passed,
                detail=detail,
            )
        )


def _match_naive_tokens(query: str, items: list[_NaiveEntry], *, limit: int | None) -> list[str]:
    q_tokens = set(tokenize_for_fts(query))
    if not q_tokens:
        ordered = sorted(items, key=lambda it: it.order_index, reverse=True)
        sliced = ordered if limit is None else ordered[:limit]
        return [it.text for it in sliced]

    scored: list[tuple[int, int, str]] = []
    for item in items:
        overlap = len(q_tokens & item.query_tokens)
        if overlap > 0:
            scored.append((overlap, item.order_index, item.text))
    scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
    if limit is not None:
        scored = scored[:limit]
    return [row[2] for row in scored]


def _lww_find_matching_slot(
    text: str,
    extracted_subject: str,
    active_slots: list[_NaiveEntry],
) -> int | None:
    if extracted_subject != "unknown":
        for idx, slot in enumerate(active_slots):
            if slot.subject_key == extracted_subject:
                return idx

    snakes = _extract_snake_identifiers(text)
    if snakes:
        primary = snakes[0]
        for idx, slot in enumerate(active_slots):
            if slot.snake_tokens and (
                slot.subject_key == primary or slot.snake_tokens[0] == primary
            ):
                return idx
        for idx, slot in enumerate(active_slots):
            if slot.snake_tokens and primary in slot.snake_tokens:
                return idx

    toks = set(tokenize_for_fts(text))
    best_idx: int | None = None
    best_overlap = 0
    for idx, slot in enumerate(active_slots):
        # Never merge records carrying explicit disjoint snake_case entity names.
        if snakes and slot.snake_tokens and not (set(snakes) & set(slot.snake_tokens)):
            continue
        overlap = len(toks & slot.query_tokens)
        if overlap >= 3 and overlap > best_overlap:
            best_overlap = overlap
            best_idx = idx
    return best_idx


def evaluate_naive_baseline(
    *,
    mode: Literal["append_all", "last_write_wins"],
    cases: list[EvalCase],
    split: str,
    distractors: list[DistractorMemory] | None = None,
) -> EvalReport:
    """Evaluate `append_all` or `last_write_wins` with policy_guard bypassed."""
    resolved_distractors = distractors if distractors is not None else load_distractors()
    extractor = RuleExtractor()

    grouped: dict[str, list[EvalCase]] = defaultdict(list)
    for case in cases:
        grouped[case.sequence_id].append(case)

    predictions: list[CasePrediction] = []
    temporal_outcomes: list[TemporalOutcome] = []
    recall_hits = 0
    recall_total = 0

    for seq_id, seq_cases in grouped.items():
        ordered = sorted(seq_cases, key=lambda c: c.step)
        entries: list[_NaiveEntry] = []
        counter = 0
        for dist in resolved_distractors:
            dist_subj = canonical_key(dist.subject_key)
            entries.append(
                _NaiveEntry(
                    item_id=dist.id,
                    subject_key=dist_subj,
                    snake_tokens=[dist_subj] if "_" in dist_subj else [],
                    text=dist.text,
                    query_tokens=set(tokenize_for_fts(dist.text)),
                    order_index=counter,
                )
            )
            counter += 1

        case_to_item_id: dict[str, str] = {}

        for case in ordered:
            t0 = time.perf_counter_ns()
            ext = extractor.extract(
                case.text,
                explicit_valid_from=case.valid_from,
                explicit_context=case.context_tags,
            )
            subj_key = canonical_key(ext.subject)
            item_tokens = set(tokenize_for_fts(case.text))

            if case.expected_candidate_refs:
                q_toks = set(tokenize_for_fts(case.text))
                cand_scored = sorted(
                    [
                        (len(q_toks & it.query_tokens), it.order_index, it.item_id)
                        for it in entries
                        if q_toks & it.query_tokens
                    ],
                    reverse=True,
                )[:5]
                top5_ids = {row[2] for row in cand_scored}
                for ref_id in case.expected_candidate_refs:
                    recall_total += 1
                    expected_item_id = case_to_item_id.get(ref_id)
                    if expected_item_id is not None and expected_item_id in top5_ids:
                        recall_hits += 1

            item_id = f"{mode}_{case.id}"
            snakes = _extract_snake_identifiers(case.text)
            if not snakes and subj_key != "unknown" and len(subj_key) < 40 and "_" in subj_key:
                snakes = [subj_key]

            if mode == "append_all":
                entries.append(
                    _NaiveEntry(
                        item_id=item_id,
                        subject_key=subj_key,
                        snake_tokens=snakes,
                        text=case.text,
                        query_tokens=item_tokens,
                        order_index=counter,
                    )
                )
                counter += 1
                pred_decision: Literal["REPLACE", "MODIFY", "COEXIST", "REJECT"] = "COEXIST"
                actual_reason = "Naive append-all stored claim verbatim with policy_guard bypassed."
            else:
                slot_idx = _lww_find_matching_slot(case.text, subj_key, entries)
                if slot_idx is not None:
                    prev = entries[slot_idx]
                    merged_snakes = list(dict.fromkeys([*prev.snake_tokens, *snakes]))
                    entries[slot_idx] = _NaiveEntry(
                        item_id=item_id,
                        subject_key=prev.subject_key,
                        snake_tokens=merged_snakes,
                        text=case.text,
                        query_tokens=item_tokens,
                        order_index=counter,
                    )
                    counter += 1
                    pred_decision = "REPLACE"
                    actual_reason = (
                        f"Naive last-write-wins overwrote slot {prev.item_id} "
                        "without trust, context, or temporal checks."
                    )
                else:
                    entries.append(
                        _NaiveEntry(
                            item_id=item_id,
                            subject_key=subj_key,
                            snake_tokens=snakes,
                            text=case.text,
                            query_tokens=item_tokens,
                            order_index=counter,
                        )
                    )
                    counter += 1
                    pred_decision = "COEXIST"
                    actual_reason = (
                        "Naive last-write-wins created new slot with policy_guard bypassed."
                    )

            case_to_item_id[case.id] = item_id
            wall_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)

            # Naive baselines never close historical backfills or flag dependents.
            ooo_ok = not case.expected_out_of_order_historical
            imp_ok = not bool(case.expected_impacted_refs)

            predictions.append(
                CasePrediction(
                    case_id=case.id,
                    sequence_id=seq_id,
                    expected_decision=case.expected_decision,
                    predicted_decision=pred_decision,
                    is_novel=case.is_novel,
                    difficulty=case.difficulty,
                    tags=case.tags,
                    engine=mode,
                    provider="none",
                    model_version=f"{mode}-v1",
                    latency_ms=wall_ms,
                    text=case.text,
                    expected_reason=case.reason,
                    actual_reason=actual_reason,
                    out_of_order_ok=ooo_ok,
                    impacted_ok=imp_ok,
                )
            )

            query_limit = None if mode == "append_all" else 5
            _evaluate_temporal_outcomes(
                case,
                lambda q, lim=query_limit, cur=entries: _match_naive_tokens(q, cur, limit=lim),
                temporal_outcomes,
            )

    return compute_metrics(
        split=split,
        engine_requested=mode,
        provider_requested=None,
        model_name=f"{mode}-v1",
        prompt_versions="none",
        distractors_seeded=len(resolved_distractors),
        cases_attempted_total=len(cases),
        predictions=predictions,
        temporal_outcomes=temporal_outcomes,
        candidate_recall_hits=recall_hits,
        candidate_recall_total=recall_total,
    )


def _compute_category_breakdown(
    cases: list[EvalCase],
    report: EvalReport,
) -> dict[str, dict[str, Any]]:
    """Compute exact per-category decision, invariant, and temporal-mode metrics."""
    fail_map = {f.case_id: f for f in report.failures}
    tq_fail_map = {tf.query_id: tf for tf in report.temporal_failures}

    def _ratio(correct: int, total: int) -> dict[str, Any]:
        acc = round(correct / total, 4) if total > 0 else None
        return {"correct": correct, "total": total, "accuracy": acc}

    non_novel_co_cases = [c for c in cases if c.expected_decision == "COEXIST" and not c.is_novel]
    novel_cases = [c for c in cases if c.is_novel]
    replace_cases = [c for c in cases if c.expected_decision == "REPLACE"]
    modify_cases = [c for c in cases if c.expected_decision == "MODIFY"]
    reject_cases = [c for c in cases if c.expected_decision == "REJECT"]
    ooo_cases = [c for c in cases if c.expected_out_of_order_historical]
    imp_cases = [c for c in cases if c.expected_impacted_refs]
    ctx_split_cases = [c for c in cases if "context_split" in c.tags]

    tq_by_mode: dict[str, list[str]] = defaultdict(list)
    for c in cases:
        for tq in c.temporal_queries:
            tq_by_mode[tq.mode].append(tq.id)

    breakdown: dict[str, dict[str, Any]] = {
        "REPLACE": _ratio(
            sum(1 for c in replace_cases if c.id not in fail_map),
            len(replace_cases),
        ),
        "MODIFY": _ratio(
            sum(1 for c in modify_cases if c.id not in fail_map),
            len(modify_cases),
        ),
        "COEXIST_non_novel": _ratio(
            sum(1 for c in non_novel_co_cases if c.id not in fail_map),
            len(non_novel_co_cases),
        ),
        "novel_COEXIST": _ratio(
            sum(1 for c in novel_cases if c.id not in fail_map),
            len(novel_cases),
        ),
        "REJECT": _ratio(
            sum(1 for c in reject_cases if c.id not in fail_map),
            len(reject_cases),
        ),
        "context_split": _ratio(
            sum(1 for c in ctx_split_cases if c.id not in fail_map),
            len(ctx_split_cases),
        ),
        "out_of_order_backfill": _ratio(
            sum(1 for c in ooo_cases if c.id not in fail_map),
            len(ooo_cases),
        ),
        "dependency_impact": _ratio(
            sum(1 for c in imp_cases if c.id not in fail_map),
            len(imp_cases),
        ),
        "temporal_current": _ratio(
            sum(1 for qid in tq_by_mode.get("current", []) if qid not in tq_fail_map),
            len(tq_by_mode.get("current", [])),
        ),
        "temporal_historical": _ratio(
            sum(1 for qid in tq_by_mode.get("historical", []) if qid not in tq_fail_map),
            len(tq_by_mode.get("historical", [])),
        ),
        "temporal_as_of": _ratio(
            sum(1 for qid in tq_by_mode.get("as_of", []) if qid not in tq_fail_map),
            len(tq_by_mode.get("as_of", [])),
        ),
        "temporal_overall": _ratio(
            report.temporal_queries_passed,
            report.temporal_queries_total,
        ),
    }
    return breakdown


def _summarize_report_entry(
    *,
    label: str,
    cases: list[EvalCase],
    report: EvalReport,
    notes: str = "",
) -> dict[str, Any]:
    cats = _compute_category_breakdown(cases, report)
    overall_correct = report.total_cases - len(report.failures)
    return {
        "system": label,
        "engine": report.engine_requested,
        "provider": report.provider_requested or "none",
        "model": report.model_name,
        "prompts": report.prompt_versions,
        "total_cases": report.total_cases,
        "overall_correct": overall_correct,
        "overall_accuracy": report.overall_accuracy,
        "macro_f1": report.macro_f1,
        "coexist_non_novel_f1": report.coexist_non_novel_metrics.f1,
        "novel_accuracy": report.novel_accuracy,
        "candidate_recall_at_5": report.candidate_recall_at_5,
        "temporal_passed": report.temporal_queries_passed,
        "temporal_total": report.temporal_queries_total,
        "temporal_accuracy": report.temporal_query_accuracy,
        "fallback_count": report.fallback_count,
        "categories": cats,
        "failing_case_ids": [f.case_id for f in report.failures],
        "failing_temporal_ids": [tf.query_id for tf in report.temporal_failures],
        "notes": notes,
    }


def _fmt_cat(cat: dict[str, Any]) -> str:
    return f"{cat['correct']}/{cat['total']}"


def format_split_markdown_table(split_data: dict[str, Any]) -> str:
    """Format one split's per-category and overall comparison markdown table."""
    split_name = str(split_data["split"]).upper()
    total_cases = int(split_data["total_cases"])
    total_tq = int(split_data["total_questions"])
    lines = [
        f"### `{split_name}` Split (`{total_cases}` inputs, `{total_tq}` temporal questions)",
        "",
        (
            f"| System | Overall (`x/{total_cases}`) | Macro-F1 *(non-novel)* "
            "| `REPLACE` | `MODIFY` | `COEXIST` *(non-novel)* | Novel | `REJECT` "
            "| `ooo_ok` | `imp_ok` "
            f"| QA Overall (`x/{total_tq}`) | QA `current` | QA `historical` | QA `as_of` |"
        ),
        (
            "| :--- | :---: | ---: | :---: | :---: | :---: | :---: | :---: "
            "| :---: | :---: | :---: | :---: | :---: | :---: |"
        ),
    ]
    for row in split_data["systems"]:
        cats = row["categories"]
        overall_cell = (
            f"{row['overall_correct']}/{row['total_cases']} ({row['overall_accuracy']:.4f})"
        )
        qa_acc = row["temporal_accuracy"]
        qa_cell = (
            f"{row['temporal_passed']}/{row['temporal_total']} ({qa_acc:.4f})"
            if qa_acc is not None
            else "n/a"
        )
        lines.append(
            f"| {row['system']} | {overall_cell} | {row['macro_f1']:.4f} "
            f"| {_fmt_cat(cats['REPLACE'])} | {_fmt_cat(cats['MODIFY'])} "
            f"| {_fmt_cat(cats['COEXIST_non_novel'])} | {_fmt_cat(cats['novel_COEXIST'])} "
            f"| {_fmt_cat(cats['REJECT'])} | {_fmt_cat(cats['out_of_order_backfill'])} "
            f"| {_fmt_cat(cats['dependency_impact'])} | {qa_cell} "
            f"| {_fmt_cat(cats['temporal_current'])} "
            f"| {_fmt_cat(cats['temporal_historical'])} "
            f"| {_fmt_cat(cats['temporal_as_of'])} |"
        )
    return "\n".join(lines)


def run_comparison(*, include_llm_replay: bool = True) -> dict[str, Any]:
    """Run baselines and optional MemoryMesh LLM cache replays on dev and frozen test."""
    distractors = load_distractors()
    splits_out: dict[str, Any] = {}

    for split_name, allow_frozen, providers in (
        ("dev", False, ["groq"]),
        ("test", True, ["groq", "gemini"]),
    ):
        cases = load_eval_cases(split_name, allow_frozen_test=allow_frozen)
        systems: list[dict[str, Any]] = []

        append_rep = evaluate_naive_baseline(
            mode="append_all",
            cases=cases,
            split=split_name,
            distractors=distractors,
        )
        systems.append(
            _summarize_report_entry(
                label="append-all (naive, no policy_guard)",
                cases=cases,
                report=append_rep,
                notes=(
                    "Stores every claim as active COEXIST without trust/injection/context guards; "
                    "returns every matching record ever seen on query."
                ),
            )
        )

        lww_rep = evaluate_naive_baseline(
            mode="last_write_wins",
            cases=cases,
            split=split_name,
            distractors=distractors,
        )
        systems.append(
            _summarize_report_entry(
                label="last-write-wins (naive, no policy_guard)",
                cases=cases,
                report=lww_rep,
                notes=(
                    "Overwrites matching entity/slot with latest write without trust, context, "
                    "backfill, or dependency logic; returns newest surviving slots on query."
                ),
            )
        )

        always_rep = evaluate_cases(
            cases=cases,
            split=split_name,
            engine="always_coexist",
            distractors=distractors,
            include_always_coexist=False,
        )
        systems.append(
            _summarize_report_entry(
                label="always_coexist (MemoryMesh policy_guard)",
                cases=cases,
                report=always_rep,
                notes=(
                    "Existing MemoryMesh harness trivial decider + policy_guard + MemoryRetriever."
                ),
            )
        )

        rule_rep = evaluate_cases(
            cases=cases,
            split=split_name,
            engine="rule_baseline",
            distractors=distractors,
            include_always_coexist=False,
        )
        systems.append(
            _summarize_report_entry(
                label="rule_baseline (MemoryMesh deterministic)",
                cases=cases,
                report=rule_rep,
                notes="MemoryMesh zero-LLM deterministic RuleExtractor + RuleDecider + policy.py.",
            )
        )

        skipped_llm: dict[str, str] = {}
        if include_llm_replay:
            for prov in providers:
                try:
                    llm_rep = evaluate_cases(
                        cases=cases,
                        split=split_name,
                        engine="llm",
                        provider=prov,
                        distractors=distractors,
                        include_always_coexist=False,
                        replay_only=True,
                        sleep_seconds=0.0,
                    )
                    systems.append(
                        _summarize_report_entry(
                            label=f"MemoryMesh llm:{prov} ({llm_rep.model_name})",
                            cases=cases,
                            report=llm_rep,
                            notes=(
                                "Replayed via --replay-only from cached live outputs "
                                "(`extract_v1+decide_v2`)."
                            ),
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    skipped_llm[prov] = str(exc)

        splits_out[split_name] = {
            "split": split_name,
            "total_cases": len(cases),
            "total_questions": sum(len(c.temporal_queries) for c in cases),
            "distractors_seeded": len(distractors),
            "systems": systems,
            "skipped_llm_replay": skipped_llm,
        }

    return {
        "post_freeze_note": (
            "Post-freeze baseline comparison (`append-all`, `last-write-wins` vs MemoryMesh) "
            "evaluated separately on dev and SHA-256-verified frozen test. Prompt defaults "
            "(`extract_v1+decide_v2`), `eval/run.py`, and frozen eval files unchanged."
        ),
        "reproduce_command": "uv run python eval/baseline_comparison.py",
        "splits": splits_out,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint writing JSON results and printing markdown comparison tables."""
    parser = argparse.ArgumentParser(
        description="Run post-freeze naive baselines vs MemoryMesh on dev and frozen test."
    )
    parser.add_argument("--json-out", type=Path, default=_DEFAULT_JSON_OUT)
    parser.add_argument(
        "--deterministic-only",
        action="store_true",
        help="Skip --replay-only LLM runs if local runs/ cache files are absent.",
    )
    args = parser.parse_args(argv)

    payload = run_comparison(include_llm_replay=not args.deterministic_only)
    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    md_parts = [
        format_split_markdown_table(payload["splits"]["dev"]),
        "",
        format_split_markdown_table(payload["splits"]["test"]),
    ]
    print("\n".join(md_parts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
