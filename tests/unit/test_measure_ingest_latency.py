"""Offline unit check for eval/measure_ingest_latency.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from eval.measure_ingest_latency import run_benchmark  # noqa: E402


def test_offline_ingest_latency_benchmark_counts_zero_llm_calls() -> None:
    """Offline measurement path records 0 LLM calls across local SQLite/rule steps."""
    report = run_benchmark(offline_only=True, sleep_seconds=0.0)
    local = report["local_sqlite_rule_measurement"]
    assert len(local["steps"]) == 4
    assert all(step["llm_http_calls"] == 0 for step in local["steps"])
    assert local["steps"][-1]["decision"] == "REJECT"
    assert local["steps"][-1]["decision_engine"] == "policy_guard"
    assert report["skipped_providers"] == {"all": "--offline-only requested"}


def test_committed_ingest_latency_json_matches_schema() -> None:
    """Committed ingest_latency_measurement.json has expected measured fields."""
    json_path = _REPO_ROOT / "eval" / "results" / "ingest_latency_measurement.json"
    assert json_path.exists()
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["reproduce_command"] == "uv run python eval/measure_ingest_latency.py"
    assert data["local_sqlite_rule_measurement"]["ingest_p95_ms"] >= 0.0
    assert len(data["live_provider_measurements"]) >= 1
