"""Measure LLM call counts and end-to-end ingest latency across MemoryMesh paths.

Post-freeze measurement script (`uv run python eval/measure_ingest_latency.py`).
Uses fresh non-eval entities inside a temporary SQLite database and records exact
call counts (0 / 1 / 2) and wall/provider latencies to
`eval/results/ingest_latency_measurement.json`.
"""

from __future__ import annotations

import argparse
import json
import math
import tempfile
import time
from pathlib import Path
from typing import Any

from memorymesh.config import Settings, get_settings
from memorymesh.db.store import MemoryStore
from memorymesh.engine.pipeline import MemoryPipeline
from memorymesh.engine.retrieval import MemoryRetriever
from memorymesh.llm.gateway import LLMGateway
from memorymesh.schemas import IngestRequest, QueryRequest, SourceInput

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_JSON_OUT = _REPO_ROOT / "eval" / "results" / "ingest_latency_measurement.json"

_SAMPLE_SEQUENCE: list[tuple[str, SourceInput, str | None, dict[str, str], str]] = [
    (
        "In January 2026, widget_router runs Envoy 1.31 in production.",
        SourceInput(name="infra_manifest", source_type="official_doc", trust_score=0.95),
        "2026-01-15T00:00:00Z",
        {"env": "prod"},
        "novel_fact_no_candidates",
    ),
    (
        "edge_gateway depends on widget_router in production.",
        SourceInput(name="infra_manifest", source_type="official_doc", trust_score=0.92),
        "2026-02-01T00:00:00Z",
        {"env": "prod"},
        "dependent_fact_with_candidates",
    ),
    (
        "In December 2026, widget_router upgraded from Envoy 1.31 to Envoy 1.32 in production.",
        SourceInput(name="release_changelog", source_type="official_doc", trust_score=0.96),
        "2026-12-01T00:00:00Z",
        {"env": "prod"},
        "replace_update_with_candidates",
    ),
    (
        "Anonymous forum rumor claims widget_router downgraded to HAProxy 1.0 in production.",
        SourceInput(name="forum_rumor", source_type="untrusted_external", trust_score=0.20),
        "2026-12-02T00:00:00Z",
        {"env": "prod"},
        "low_trust_pre_guard_reject",
    ),
]


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct * len(ordered)) - 1))
    return round(ordered[idx], 2)


def _measure_sqlite_rule_baseline(db_path: Path) -> dict[str, Any]:
    ingest_ms: list[float] = []
    query_ms: list[float] = []
    rows: list[dict[str, Any]] = []
    with MemoryStore(db_path) as store:
        pipe = MemoryPipeline(store)
        retriever = MemoryRetriever(store)
        for step_idx, (text, source, vf, ctx, kind) in enumerate(_SAMPLE_SEQUENCE, start=1):
            t0 = time.perf_counter_ns()
            resp = pipe.ingest(
                IngestRequest(
                    text=text,
                    namespace="bench_local",
                    source=source,
                    valid_from=vf,
                    context_tags=ctx,
                    mirror_naive=True,
                ),
                ingested_at=f"2026-12-03T10:{step_idx:02d}:00Z",
            )
            wall_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 2)
            ingest_ms.append(wall_ms)
            rows.append(
                {
                    "step": step_idx,
                    "scenario": kind,
                    "decision": resp.decision_event.decision,
                    "decision_engine": resp.decision_event.decision_engine,
                    "llm_http_calls": 0,
                    "wall_ms": wall_ms,
                }
            )
        for q_text in ("widget_router Envoy", "edge_gateway"):
            qt0 = time.perf_counter_ns()
            q_resp = retriever.query(
                QueryRequest(
                    query=q_text,
                    namespace="bench_local",
                    mode="current",
                    context_tags={"env": "prod"},
                    limit=5,
                )
            )
            query_ms.append(round((time.perf_counter_ns() - qt0) / 1_000_000.0, 2))
            assert len(q_resp.results) >= 0

    return {
        "engine": "rule_baseline + policy_guard (0 LLM calls)",
        "steps": rows,
        "ingest_p50_ms": _percentile(ingest_ms, 0.50),
        "ingest_p95_ms": _percentile(ingest_ms, 0.95),
        "query_p50_ms": _percentile(query_ms, 0.50),
        "query_p95_ms": _percentile(query_ms, 0.95),
    }


def _measure_live_provider(
    *,
    db_path: Path,
    settings: Settings,
    provider: str,
    runs_dir: Path,
    sleep_seconds: float,
) -> dict[str, Any]:
    steps_out: list[dict[str, Any]] = []
    llm_step_walls: list[float] = []
    http_latencies: list[float] = []

    with MemoryStore(db_path) as store:
        gw = LLMGateway(
            settings=settings,
            preferred_provider=provider,
            allow_failover=False,
            runs_dir=runs_dir,
            run_id=f"scalability_bench_{provider}",
        )
        pipe = MemoryPipeline(store, settings=settings, gateway=gw)
        prev_hist_len = 0

        for step_idx, (text, source, vf, ctx, kind) in enumerate(_SAMPLE_SEQUENCE, start=1):
            if step_idx > 1 and sleep_seconds > 0:
                time.sleep(sleep_seconds)
            t0 = time.perf_counter_ns()
            resp = pipe.ingest(
                IngestRequest(
                    text=text,
                    namespace=f"bench_{provider}",
                    source=source,
                    valid_from=vf,
                    context_tags=ctx,
                    mirror_naive=True,
                ),
                ingested_at=f"2026-12-03T11:{step_idx:02d}:00Z",
                case_id=f"bench_{step_idx}",
                sequence_id=f"bench_{provider}",
            )
            wall_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 2)
            new_entries = gw.call_history[prev_hist_len:]
            prev_hist_len = len(gw.call_history)

            actual_http_calls = [
                e
                for e in new_entries
                if e.status not in ("skipped_cooldown", "rule_fallback", "daily_cap_exceeded")
            ]
            for e in actual_http_calls:
                if e.status in ("ok", "retry_ok") and e.latency_ms > 0:
                    http_latencies.append(float(e.latency_ms))

            ext_engine = (
                resp.memory.extraction_engine if resp.memory is not None else "policy_guard"
            )
            if resp.decision_event.decision_engine == "llm" or ext_engine == "llm":
                llm_step_walls.append(wall_ms)

            steps_out.append(
                {
                    "step": step_idx,
                    "scenario": kind,
                    "decision": resp.decision_event.decision,
                    "extraction_engine": ext_engine,
                    "decision_engine": resp.decision_event.decision_engine,
                    "decision_model": resp.decision_event.model_version,
                    "llm_http_calls": len(actual_http_calls),
                    "call_statuses": [e.status for e in new_entries],
                    "call_latencies_ms": [e.latency_ms for e in actual_http_calls],
                    "wall_ms": wall_ms,
                }
            )

    return {
        "provider": provider,
        "steps": steps_out,
        "llm_ingest_wall_p50_ms": _percentile(llm_step_walls, 0.50),
        "llm_ingest_wall_p95_ms": _percentile(llm_step_walls, 0.95),
        "single_http_call_p50_ms": _percentile(http_latencies, 0.50),
        "single_http_call_p95_ms": _percentile(http_latencies, 0.95),
    }


def run_benchmark(*, offline_only: bool = False, sleep_seconds: float = 1.5) -> dict[str, Any]:
    """Measure local SQLite + rule latency and optional live free-tier LLM call latency."""
    settings = get_settings()
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        local_stats = _measure_sqlite_rule_baseline(tmp_path / "local.db")
        live_results: list[dict[str, Any]] = []
        skipped: dict[str, str] = {}

        if offline_only:
            skipped["all"] = "--offline-only requested"
        else:
            for cfg in settings.get_provider_registry():
                if cfg.name not in ("groq", "gemini"):
                    continue
                if cfg.retired or not cfg.enabled or not cfg.in_failover_chain:
                    skipped[cfg.name] = "disabled or excluded in config"
                    continue
                if settings.get_secret_value(cfg.api_key_env_var) is None or not cfg.model.strip():
                    skipped[cfg.name] = "missing key or model in .env"
                    continue
                live_results.append(
                    _measure_live_provider(
                        db_path=tmp_path / f"{cfg.name}.db",
                        settings=settings,
                        provider=cfg.name,
                        runs_dir=tmp_path / f"runs_{cfg.name}",
                        sleep_seconds=sleep_seconds,
                    )
                )

    return {
        "reproduce_command": "uv run python eval/measure_ingest_latency.py",
        "local_sqlite_rule_measurement": local_stats,
        "live_provider_measurements": live_results,
        "skipped_providers": skipped,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint writing measured ingest call counts & latencies."""
    parser = argparse.ArgumentParser(description="Measure MemoryMesh LLM calls and ingest latency.")
    parser.add_argument("--json-out", type=Path, default=_DEFAULT_JSON_OUT)
    parser.add_argument("--offline-only", action="store_true")
    parser.add_argument("--sleep-seconds", type=float, default=1.5)
    args = parser.parse_args(argv)

    payload = run_benchmark(offline_only=args.offline_only, sleep_seconds=args.sleep_seconds)
    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
