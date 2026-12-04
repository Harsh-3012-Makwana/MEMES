"""Step 3A integration tests: FastAPI endpoints, 6-step demo replay, limits, and SQLite."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from memorymesh.api.app import create_app
from memorymesh.config import ProviderConfig, Settings
from memorymesh.db.store import MemoryStore
from memorymesh.llm.base import AdapterResult, ProviderRequestError
from memorymesh.llm.gateway import LLMGateway


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _DemoLlmAdapter:
    """Deterministic fake LLM adapter returning strict schema JSON for the 6 demo steps."""

    def __init__(self, *, fail_provider: str | None = None, error_kind: str = "rate_limit") -> None:
        self.fail_provider = fail_provider
        self.error_kind = error_kind
        self.calls: list[tuple[str, str]] = []

    @staticmethod
    def _parse_claim_block(user_msg: str) -> str:
        m = re.search(
            r"<untrusted_claim>\s*(.*?)\s*</untrusted_claim>",
            user_msg,
            re.DOTALL,
        )
        return m.group(1) if m else user_msg

    @staticmethod
    def _parse_candidates(user_msg: str) -> list[dict[str, object]]:
        m = re.search(
            r"<stored_memory_data>\s*(.*?)\s*</stored_memory_data>",
            user_msg,
            re.DOTALL,
        )
        if not m:
            return []
        raw_block = m.group(1).strip()
        if not raw_block or raw_block == "(none)":
            return []
        return [json.loads(line) for line in raw_block.splitlines() if line.strip()]

    def complete(
        self,
        *,
        provider: ProviderConfig,
        api_key: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        timeout_seconds: float,
    ) -> AdapterResult:
        del api_key, temperature, max_tokens, timeout_seconds
        self.calls.append((provider.name, provider.model))

        if self.fail_provider == provider.name:
            raise ProviderRequestError(
                provider_name=provider.name,
                error_kind="rate_limit" if self.error_kind == "rate_limit" else "timeout",
                safe_message=f"Simulated {self.error_kind} from {provider.name}",
            )

        sys_msg = messages[0]["content"]
        user_msg = messages[-1]["content"]

        extract_claim = self._parse_claim_block(user_msg)
        if "ExtractedClaim" in sys_msg:
            if "Python 3.12" in extract_claim:
                payload = {
                    "subject": "api_service",
                    "predicate": "python_version",
                    "object_value": "Python 3.12",
                    "normalized_claim": "api_service uses Python 3.12 in production",
                    "context_tags": {"env": "prod"},
                    "valid_from_text": "2026-06-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": list[str](),
                    "extraction_confidence": 0.96,
                    "is_negation_or_retirement": False,
                }
            elif "Python 3.10" in extract_claim:
                payload = {
                    "subject": "api_service",
                    "predicate": "python_version",
                    "object_value": "Python 3.10",
                    "normalized_claim": "api_service uses Python 3.10 in production",
                    "context_tags": {"env": "prod"},
                    "valid_from_text": (
                        "2025-01-15" if "January 2025" in extract_claim else "2026-10-01"
                    ),
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": list[str](),
                    "extraction_confidence": 0.95,
                    "is_negation_or_retirement": False,
                }
            elif "build_worker depends on api_service" in extract_claim:
                payload = {
                    "subject": "build_worker",
                    "predicate": "depends_on",
                    "object_value": "api_service",
                    "normalized_claim": "build_worker depends on api_service in production",
                    "context_tags": {"env": "prod"},
                    "valid_from_text": "2025-02-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": ["api_service"],
                    "extraction_confidence": 0.92,
                    "is_negation_or_retirement": False,
                }
            elif "Python 3.13" in extract_claim:
                payload = {
                    "subject": "api_service",
                    "predicate": "python_version",
                    "object_value": "Python 3.13",
                    "normalized_claim": "api_service runs Python 3.13 in sandbox",
                    "context_tags": {"env": "sandbox"},
                    "valid_from_text": "2026-07-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": list[str](),
                    "extraction_confidence": 0.90,
                    "is_negation_or_retirement": False,
                }
            elif "Python 3.9" in extract_claim:
                payload = {
                    "subject": "api_service",
                    "predicate": "python_version",
                    "object_value": "Python 3.9",
                    "normalized_claim": "api_service used Python 3.9 in production",
                    "context_tags": {"env": "prod"},
                    "valid_from_text": "2024-02-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": list[str](),
                    "extraction_confidence": 0.91,
                    "is_negation_or_retirement": False,
                }
            else:
                payload = {
                    "subject": "api_service",
                    "predicate": "database_engine",
                    "object_value": "PostgreSQL 16",
                    "normalized_claim": "api_service uses PostgreSQL 16 in production",
                    "context_tags": {"env": "prod"},
                    "valid_from_text": "2026-10-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": list[str](),
                    "extraction_confidence": 0.94,
                    "is_negation_or_retirement": False,
                }
            return AdapterResult(
                raw_text=json.dumps(payload),
                token_usage={"prompt_tokens": 40, "completion_tokens": 25},
                latency_ms=12,
            )

        candidates = self._parse_candidates(user_msg)
        claim_text = self._parse_claim_block(user_msg)
        if "build_worker" in claim_text:
            api_cands = [
                str(c["id"])
                for c in candidates
                if c.get("subject") == "api_service" and c.get("status") == "active"
            ]
            decision_payload = {
                "decision": "COEXIST",
                "target_memory_ids": api_cands[:1],
                "relation_type": "DEPENDS_ON",
                "reason": "build_worker runtime depends on active api_service.",
                "confidence": 0.90,
                "is_novel": False,
                "proposed_valid_from": "2025-02-01",
                "dependency_targets": api_cands[:1],
            }
        elif "Python 3.12" in claim_text:
            py310 = [
                str(c["id"])
                for c in candidates
                if "3.10" in str(c.get("object", "")) and c.get("status") == "active"
            ]
            decision_payload = {
                "decision": "REPLACE",
                "target_memory_ids": py310[:1],
                "relation_type": "SUPERSEDES",
                "reason": "Python 3.12 supersedes Python 3.10 in production.",
                "confidence": 0.95,
                "is_novel": False,
                "proposed_valid_from": "2026-06-01",
                "dependency_targets": list[str](),
            }
        elif "Python 3.13" in claim_text:
            py312 = [
                str(c["id"])
                for c in candidates
                if "3.12" in str(c.get("object", "")) and c.get("status") == "active"
            ]
            decision_payload = {
                "decision": "COEXIST",
                "target_memory_ids": py312[:1],
                "relation_type": "COEXISTS_WITH",
                "reason": "Sandbox Python 3.13 coexists independently with production Python 3.12.",
                "confidence": 0.92,
                "is_novel": False,
                "proposed_valid_from": "2026-07-01",
                "dependency_targets": list[str](),
            }
        elif "Python 3.9" in claim_text:
            py312 = [
                str(c["id"])
                for c in candidates
                if "3.12" in str(c.get("object", "")) and c.get("status") == "active"
            ]
            decision_payload = {
                "decision": "REPLACE",
                "target_memory_ids": py312[:1],
                "relation_type": "SUPERSEDES",
                "reason": "2024 historical statement for api_service python_version.",
                "confidence": 0.90,
                "is_novel": False,
                "proposed_valid_from": "2024-02-01",
                "dependency_targets": list[str](),
            }
        elif "Python 3.10" in claim_text:
            py312 = [
                str(c["id"])
                for c in candidates
                if "3.12" in str(c.get("object", "")) and c.get("status") == "active"
            ]
            decision_payload = {
                "decision": "REPLACE",
                "target_memory_ids": py312[:1],
                "relation_type": "SUPERSEDES",
                "reason": "Medium-trust claim asserts Python 3.10 in prod.",
                "confidence": 0.80,
                "is_novel": False,
                "proposed_valid_from": "2026-10-01",
                "dependency_targets": list[str](),
            }
        else:
            decision_payload = {
                "decision": "COEXIST",
                "target_memory_ids": list[str](),
                "relation_type": None,
                "reason": "Distinct attribute stored cleanly.",
                "confidence": 0.91,
                "is_novel": True,
                "proposed_valid_from": None,
                "dependency_targets": list[str](),
            }

        return AdapterResult(
            raw_text=json.dumps(decision_payload),
            token_usage={"prompt_tokens": 60, "completion_tokens": 30},
            latency_ms=15,
        )


def _make_settings(
    tmp_path: Path,
    *,
    enable_demo: bool = False,
    enable_docs: bool = False,
    with_providers: bool = True,
    ingest_rpm: int = 30,
    query_rpm: int = 60,
    daily_cap: int = 500,
    max_bytes: int = 65536,
) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        MEMORYMESH_DB_PATH=str(tmp_path / "api_test.db"),
        MEMORYMESH_RUNS_DIR=str(tmp_path / "runs"),
        MEMORYMESH_ENABLE_DEMO_ENDPOINTS=enable_demo,
        MEMORYMESH_ENABLE_API_DOCS=enable_docs,
        MEMORYMESH_RATE_LIMIT_INGEST_PER_MIN=ingest_rpm,
        MEMORYMESH_RATE_LIMIT_QUERY_PER_MIN=query_rpm,
        MEMORYMESH_DAILY_LLM_CALL_CAP=daily_cap,
        MEMORYMESH_MAX_REQUEST_BYTES=max_bytes,
        GEMINI_API_KEY="super-secret-gemini-value-do-not-expose" if with_providers else None,
        GEMINI_MODEL="gemini-fake-demo" if with_providers else "",
        GEMINI_ENABLED=with_providers,
        GEMINI_PRIORITY=1,
        GROQ_API_KEY="super-secret-groq-value-do-not-expose" if with_providers else None,
        GROQ_MODEL="groq-fake-demo" if with_providers else "",
        GROQ_ENABLED=with_providers,
        GROQ_PRIORITY=2,
    )


def test_health_docs_gating_security_headers_and_no_cors(tmp_path: Path) -> None:
    """Default app hides Swagger/OpenAPI, omits CORS headers, and never leaks secrets."""
    settings = _make_settings(tmp_path, enable_demo=False, enable_docs=False)
    gw = LLMGateway(settings=settings, runs_dir=tmp_path / "runs")
    with MemoryStore(tmp_path / "h.db") as store:
        app = create_app(settings=settings, store=store, gateway=gw)
        with TestClient(app) as client:
            health = client.get("/health", headers={"Origin": "https://evil.example"})
            assert health.status_code == 200
            assert "access-control-allow-origin" not in health.headers
            assert health.headers.get("x-content-type-options") == "nosniff"
            assert health.headers.get("x-frame-options") == "DENY"
            assert health.headers.get("x-request-id", "").startswith("req_")
            assert "super-secret" not in health.text
            body = health.json()
            assert body["status"] == "ok"
            assert body["demo_endpoints_enabled"] is False
            assert body["api_docs_enabled"] is False
            assert body["daily_llm_usage"]["daily_cap"] == 500
            assert any(p["name"] == "gemini" and p["status"] == "ready" for p in body["providers"])

            for hidden in ("/docs", "/redoc", "/openapi.json"):
                res = client.get(hidden)
                assert res.status_code == 404
                err = res.json()
                assert err["error"]["code"] == "not_found"

    docs_settings = _make_settings(tmp_path, enable_docs=True)
    with MemoryStore(tmp_path / "h2.db") as store2:
        app_docs = create_app(settings=docs_settings, store=store2)
        with TestClient(app_docs) as client2:
            assert client2.get("/docs").status_code == 200
            assert client2.get("/openapi.json").status_code == 200


def test_demo_gating_and_namespace_restriction(tmp_path: Path) -> None:
    """Demo endpoints return 403 when disabled and 400 for non-demo* namespaces."""
    disabled_settings = _make_settings(tmp_path, enable_demo=False, with_providers=False)
    with MemoryStore(tmp_path / "d1.db") as store:
        app = create_app(settings=disabled_settings, store=store)
        with TestClient(app) as client:
            r_seed = client.post("/demo/seed", json={"namespace": "demo"})
            r_reset = client.post("/demo/reset", json={"namespace": "demo"})
            assert r_seed.status_code == 403
            assert r_seed.json()["error"]["code"] == "demo_endpoints_disabled"
            assert r_reset.status_code == 403
            assert r_reset.json()["error"]["code"] == "demo_endpoints_disabled"

    enabled_settings = _make_settings(tmp_path, enable_demo=True, with_providers=False)
    with MemoryStore(tmp_path / "d2.db") as store2:
        app2 = create_app(settings=enabled_settings, store=store2)
        with TestClient(app2) as client2:
            bad_seed = client2.post("/demo/seed", json={"namespace": "production"})
            bad_reset = client2.post("/demo/reset", json={"namespace": "work"})
            assert bad_seed.status_code == 400
            assert bad_seed.json()["error"]["code"] == "bad_request"
            assert bad_reset.status_code == 400


def test_demo_6_step_live_record_replay_and_always_live_ingest(tmp_path: Path) -> None:
    """Live 6-step demo records cleanly; /demo/seed replays it while /ingest stays live."""
    settings = _make_settings(tmp_path, enable_demo=True, with_providers=True)
    recorded_file = tmp_path / "runs" / "demo_recorded.json"
    fake_adapter = _DemoLlmAdapter()
    gw = LLMGateway(
        settings=settings,
        gemini_adapter=fake_adapter,
        openai_adapter=fake_adapter,
        runs_dir=tmp_path / "runs",
    )

    with MemoryStore(tmp_path / "demo_api.db") as store:
        app = create_app(
            settings=settings,
            store=store,
            gateway=gw,
            recorded_demo_path=recorded_file,
        )
        with TestClient(app) as client:
            seed_live = client.post(
                "/demo/seed",
                json={"namespace": "demo_v1", "use_recorded": True, "reset": True},
            )
            assert seed_live.status_code == 200
            live_data = seed_live.json()
            assert live_data["recorded_run"] is False
            assert live_data["mode_label"] == "live LLM run (recorded)"
            assert recorded_file.is_file()
            assert len(fake_adapter.calls) > 0

            steps = {s["step"]: s["response"] for s in live_data["steps"]}
            assert steps[1]["decision_event"]["decision"] == "COEXIST"
            assert steps[1]["decision_event"]["is_novel"] is True
            assert steps[2]["decision_event"]["decision"] == "COEXIST"
            assert any(e["relation_type"] == "DEPENDS_ON" for e in steps[2]["edges"])
            assert steps[3]["decision_event"]["decision"] == "REPLACE"
            assert steps[3]["memory"]["object_value"] == "Python 3.12"
            assert len(steps[3]["impacted_dependents"]) == 1
            assert steps[3]["impacted_dependents"][0]["subject_key"] == "build_worker"
            assert steps[4]["decision_event"]["decision"] == "COEXIST"
            assert steps[4]["decision_event"]["is_novel"] is False
            assert steps[4]["memory"]["context_tags"] == {"env": "sandbox"}
            assert steps[5]["decision_event"]["decision"] == "REJECT"
            assert steps[5]["memory"] is None
            assert steps[6]["decision_event"]["decision"] == "COEXIST"
            assert steps[6]["memory"]["status"] == "superseded"
            assert steps[6]["memory"]["valid_to"] == "2025-01-15T00:00:00Z"
            assert steps[7]["decision_event"]["decision"] == "REJECT"
            assert steps[7]["memory"] is None
            assert (
                steps[7]["decision_event"]["validation_status"] == "policy_rejected_trust_override"
            )
            step3_id = steps[3]["memory"]["id"]
            assert steps[7]["decision_event"]["conflicting_memory_ids"] == [step3_id]
            assert steps[7]["decision_event"]["conflict_reason"] is not None
            assert "Python 3.12" in steps[7]["decision_event"]["conflict_reason"]

            graph = client.get("/graph", params={"namespace": "demo_v1"}).json()
            assert len(graph["impacted_memory_ids"]) == 1
            assert graph["impacted_memory_ids"][0] == steps[2]["memory"]["id"]
            assert len(graph["sources"]) >= 4

            tl_now = client.get("/timeline", params={"namespace": "demo_v1"}).json()
            assert len(tl_now["checkpoints"]) >= 4
            assert tl_now["checkpoints"] == sorted(tl_now["checkpoints"])
            active_objs = {m["object_value"] for m in tl_now["active_at_as_of"]}
            assert "Python 3.12" in active_objs
            assert "Python 3.10" not in active_objs
            assert "Python 3.9" not in active_objs

            tl_2025 = client.get(
                "/timeline",
                params={"namespace": "demo_v1", "as_of": "2025-03-01"},
            ).json()
            assert any(m["object_value"] == "Python 3.10" for m in tl_2025["active_at_as_of"])
            assert not any(m["object_value"] == "Python 3.12" for m in tl_2025["active_at_as_of"])
            assert not any(m["object_value"] == "Python 3.9" for m in tl_2025["active_at_as_of"])

            tl_2024 = client.get(
                "/timeline",
                params={"namespace": "demo_v1", "as_of": "2024-06-01"},
            ).json()
            assert any(m["object_value"] == "Python 3.9" for m in tl_2024["active_at_as_of"])

            mems_active = client.get(
                "/memories",
                params={"namespace": "demo_v1", "status": "active"},
            ).json()
            assert mems_active["count"] == 3

            decs = client.get("/decisions", params={"namespace": "demo_v1"}).json()
            assert decs["count"] == 7
            step7_id = steps[7]["decision_event"]["id"]
            step7_decs = [d for d in decs["decisions"] if d["id"] == step7_id]
            assert len(step7_decs) == 1
            assert step7_decs[0]["conflicting_memory_ids"] == [steps[3]["memory"]["id"]]
            assert "Python 3.12" in (step7_decs[0]["conflict_reason"] or "")

            cmp = client.get(
                "/compare/naive",
                params={
                    "query": "api_service Python",
                    "namespace": "demo_v1",
                    "context": json.dumps({"env": "prod"}),
                },
            ).json()
            assert (
                cmp["naive_label"]
                == "Append-only store (keyword retrieval, no conflict resolution)"
            )
            mm_objs = [item["memory"]["object_value"] for item in cmp["memorymesh_results"]]
            assert mm_objs[0] == "Python 3.12"
            assert all(
                stale not in mm_objs for stale in ("Python 3.10", "Python 3.9", "Python 3.13")
            )
            assert len(cmp["naive_results"]) >= 4

    # Replay mode in a second store using a failing primary that proves /demo/seed skips LLMs
    # while free-text /ingest runs live and reports failover notices.
    fail_gemini_adapter = _DemoLlmAdapter(fail_provider="gemini", error_kind="rate_limit")
    gw_replay = LLMGateway(
        settings=settings,
        gemini_adapter=fail_gemini_adapter,
        openai_adapter=fail_gemini_adapter,
        runs_dir=tmp_path / "runs_replay",
    )
    with MemoryStore(tmp_path / "replay_api.db") as store_replay:
        app_replay = create_app(
            settings=settings,
            store=store_replay,
            gateway=gw_replay,
            recorded_demo_path=recorded_file,
        )
        with TestClient(app_replay) as client_replay:
            replayed = client_replay.post(
                "/demo/seed",
                json={"namespace": "demo_replay", "use_recorded": True, "reset": True},
            )
            assert replayed.status_code == 200
            rep_body = replayed.json()
            assert rep_body["recorded_run"] is True
            assert rep_body["mode_label"] == "recorded run"
            assert len(fail_gemini_adapter.calls) == 0

            rep_graph = client_replay.get("/graph", params={"namespace": "demo_replay"}).json()
            assert len(rep_graph["impacted_memory_ids"]) == 1
            rep_steps = {s["step"]: s["response"] for s in rep_body["steps"]}
            assert rep_steps[7]["decision_event"]["decision"] == "REJECT"
            assert rep_steps[7]["decision_event"]["conflicting_memory_ids"] == [
                rep_steps[3]["memory"]["id"]
            ]
            assert "Python 3.12" in (rep_steps[7]["decision_event"]["conflict_reason"] or "")

            # Free-text /ingest must ALWAYS run live (triggers gemini failover -> groq).
            live_ingest = client_replay.post(
                "/ingest",
                json={
                    "text": "api_service uses PostgreSQL 16 in production.",
                    "namespace": "demo_replay",
                    "context_tags": {"env": "prod"},
                },
            )
            assert live_ingest.status_code == 200
            ing_body = live_ingest.json()
            assert len(fail_gemini_adapter.calls) >= 2
            assert ing_body["memory"]["extraction_engine"] == "llm"
            assert ing_body["memory"]["extraction_provider"] == "groq"
            assert any(
                "Provider gemini failed (rate_limit), used groq." in n
                for n in ing_body["failover_notices"]
            )

            # /demo/reset clears demo_replay
            reset_res = client_replay.post("/demo/reset", json={"namespace": "demo_replay"})
            assert reset_res.status_code == 200
            assert reset_res.json()["deleted"]["memories"] == 6
            after_mems = client_replay.get("/memories", params={"namespace": "demo_replay"}).json()
            assert after_mems["count"] == 0


def test_no_providers_reports_honest_rule_fallback(tmp_path: Path) -> None:
    """Without configured LLM keys, /ingest and /demo/seed never masquerade rules as LLM."""
    settings = _make_settings(tmp_path, enable_demo=True, with_providers=False)
    rec_path = tmp_path / "runs" / "demo_recorded.json"
    with MemoryStore(tmp_path / "nofake.db") as store:
        app = create_app(settings=settings, store=store, recorded_demo_path=rec_path)
        with TestClient(app) as client:
            ing = client.post(
                "/ingest",
                json={"text": "cache_node uses Redis 7.2.", "namespace": "ops"},
            )
            assert ing.status_code == 200
            body = ing.json()
            assert body["memory"]["extraction_engine"] == "rule_fallback"
            assert body["decision_event"]["decision_engine"] == "rule_fallback"
            assert body["decision_event"]["provider"] == "none"
            assert (
                "No live LLM provider configured; used rule_fallback." in body["failover_notices"]
            )

            seed = client.post("/demo/seed", json={"namespace": "demo_rule", "use_recorded": True})
            assert seed.status_code == 200
            seed_body = seed.json()
            assert seed_body["recorded_run"] is False
            assert seed_body["mode_label"] == "rule_fallback (no live LLM provider available)"
            assert not rec_path.exists()


def test_rate_limiting_and_daily_llm_cap_persistence(tmp_path: Path) -> None:
    """Enforce per-IP 429 limits with Retry-After and persisted daily LLM call caps."""
    clock = _FakeClock(5000.0)
    settings = _make_settings(
        tmp_path,
        ingest_rpm=2,
        query_rpm=3,
        daily_cap=1,
    )
    adapter = _DemoLlmAdapter()
    gw = LLMGateway(
        settings=settings,
        gemini_adapter=adapter,
        openai_adapter=adapter,
        runs_dir=tmp_path / "runs",
        clock=clock,
    )
    with MemoryStore(tmp_path / "limits.db") as store:
        app = create_app(settings=settings, store=store, gateway=gw, clock=clock)
        with TestClient(app) as client:
            # 1st ingest uses 1 LLM call (daily_cap=1 exhausted during extract,
            # so decide fast-path skipped & falls back cleanly to rule_fallback).
            r1 = client.post(
                "/ingest",
                json={"text": "api_service uses Python 3.10 in production."},
            )
            assert r1.status_code == 200
            r1_body = r1.json()
            assert r1_body["memory"]["extraction_engine"] == "llm"
            assert r1_body["decision_event"]["decision_engine"] == "rule_fallback"
            assert any("Daily LLM call cap (1) reached" in n for n in r1_body["failover_notices"])

            # 2nd ingest uses 0 LLM calls because daily cap already reached!
            calls_before = len(adapter.calls)
            r2 = client.post(
                "/ingest",
                json={"text": "api_service uses Python 3.12 in production."},
            )
            assert r2.status_code == 200
            assert len(adapter.calls) == calls_before
            assert r2.json()["memory"]["extraction_engine"] == "rule_fallback"

            # 3rd ingest within same minute hits per-IP rate limit (429 + Retry-After)
            r3 = client.post(
                "/ingest",
                json={"text": "api_service uses Python 3.13 in production."},
            )
            assert r3.status_code == 429
            assert int(r3.headers["retry-after"]) >= 1
            assert r3.json()["error"]["code"] == "rate_limit_exceeded"

            # Query rate limit: 3 allowed, 4th -> 429
            for _ in range(3):
                assert client.post("/query", json={"query": "python"}).status_code == 200
            q4 = client.post("/query", json={"query": "python"})
            assert q4.status_code == 429
            assert int(q4.headers["retry-after"]) >= 1

            # Window expiration restores quota
            clock.advance(61.0)
            assert client.post("/query", json={"query": "python"}).status_code == 200

            health = client.get("/health").json()
            assert health["daily_llm_usage"]["calls_used"] == 1
            assert health["daily_llm_usage"]["daily_cap"] == 1

    # Verify daily counter persists on disk in daily_llm_usage.json for a fresh gateway
    gw_restarted = LLMGateway(settings=settings, runs_dir=tmp_path / "runs")
    _day, used, cap = gw_restarted.get_daily_usage()
    assert used == 1
    assert cap == 1
    assert gw_restarted.is_daily_cap_reached() is True


def test_standard_error_envelopes_body_limit_and_no_stack_trace(tmp_path: Path) -> None:
    """Validation, bad dates, oversized payloads, and 500s return clean StandardErrorResponse."""
    settings = _make_settings(tmp_path, max_bytes=1024, with_providers=False)
    with MemoryStore(tmp_path / "errs.db") as store:
        app = create_app(settings=settings, store=store, frontend_dir=tmp_path / "no_ui")

        @app.get("/_test_boom")
        def _boom() -> dict[str, str]:
            raise RuntimeError("secret_db_connection_string_should_never_leak")

        with TestClient(app, raise_server_exceptions=False) as client:
            bad_val = client.post("/ingest", json={"text": ""})
            assert bad_val.status_code == 422
            v_err = bad_val.json()["error"]
            assert v_err["code"] == "validation_error"
            assert v_err["request_id"].startswith("req_")
            assert isinstance(v_err["details"], list)

            bad_date = client.get("/timeline", params={"as_of": "not-a-real-date"})
            assert bad_date.status_code == 400
            assert bad_date.json()["error"]["code"] == "bad_request"

            too_big = client.post(
                "/ingest",
                content=json.dumps({"text": "x" * 1500}),
                headers={"Content-Type": "application/json"},
            )
            assert too_big.status_code == 413
            assert too_big.json()["error"]["code"] == "payload_too_large"
            assert "x-request-id" in too_big.headers

            boom_res = client.get("/_test_boom")
            assert boom_res.status_code == 500
            boom_body = boom_res.json()
            assert boom_body["error"]["code"] == "internal_error"
            assert boom_body["error"]["message"] == "An internal server error occurred."
            assert "Traceback" not in boom_res.text
            assert "RuntimeError" not in boom_res.text
            assert "secret_db_connection_string" not in boom_res.text


@pytest.mark.parametrize("bad_ctx", ["not-json", "[1,2,3]"])
def test_compare_naive_rejects_malformed_context(tmp_path: Path, bad_ctx: str) -> None:
    """Malformed context query param yields structured 400 error."""
    settings = _make_settings(tmp_path, with_providers=False)
    with MemoryStore(tmp_path / "ctx.db") as store:
        app = create_app(settings=settings, store=store)
        with TestClient(app) as client:
            res = client.get("/compare/naive", params={"query": "python", "context": bad_ctx})
            assert res.status_code == 400
            assert res.json()["error"]["code"] == "bad_request"


def test_static_frontend_assets_and_plain_text_ui_contracts(tmp_path: Path) -> None:
    """Static UI & vendored D3/Dagre assets serve 200 OK with strict textContent rendering."""
    settings = _make_settings(tmp_path, enable_demo=True, with_providers=False)
    frontend_dir = Path(__file__).resolve().parents[2] / "frontend"
    with MemoryStore(tmp_path / "ui.db") as store:
        app = create_app(settings=settings, store=store, frontend_dir=frontend_dir)
        with TestClient(app) as client:
            for route in (
                "/",
                "/styles.css",
                "/app.js",
                "/vendor/d3.min.js",
                "/vendor/dagre.min.js",
            ):
                resp = client.get(route)
                assert resp.status_code == 200, f"Expected 200 OK for {route}"

            index_html = client.get("/").text
            assert "./vendor/d3.min.js" in index_html
            assert "./vendor/dagre.min.js" in index_html
            assert "tt-slider" in index_html
            assert "compare-naive-title" in index_html
            assert "api_service python_version" in index_html
            assert "btn-preset-current-prod" in index_html
            assert "btn-preset-before-2026" in index_html
            assert "btn-preset-sandbox" in index_html
            assert "compare-summary" in index_html
            assert "last-result-conflict" in index_html

            app_js = client.get("/app.js").text
            assert "innerHTML" not in app_js
            assert "outerHTML" not in app_js
            assert "insertAdjacentHTML" not in app_js
            assert "document.write" not in app_js
            assert "textContent" in app_js
            assert "recorded run" in app_js
            assert "(recorded run)" in app_js
            assert "rule_fallback" in app_js
            assert "prompt=${ev.prompt_version}" in app_js
            assert "timeline order" in app_js
            assert "mm-node-headline" in app_js
            assert "scheduleFitGraphView" in app_js
            assert "6000" in app_js
            assert "Conflicts with:" in app_js
            assert "conflicting_memory_ids" in app_js
            assert "conflict_reason" in app_js
            assert "formatConflictLine" in app_js

            styles_css = client.get("/styles.css").text
            assert "mm-node-headline" in styles_css
            assert "font-size: 17px" in styles_css
            assert ".conflict-line" in styles_css


@pytest.mark.parametrize("endpoint", ["/ingest", "/query", "/demo/seed", "/demo/reset"])
@pytest.mark.parametrize("bad_body", [b"", b"   ", b"not-json", b"[1, 2]"])
def test_empty_and_invalid_json_post_bodies_return_clean_400(
    tmp_path: Path, endpoint: str, bad_body: bytes
) -> None:
    """Empty or non-JSON-object POST bodies return 400 bad_request."""
    settings = _make_settings(tmp_path, enable_demo=True, with_providers=False)
    with MemoryStore(tmp_path / "empty_body.db") as store:
        app = create_app(settings=settings, store=store)
        with TestClient(app) as client:
            res = client.post(
                endpoint,
                content=bad_body,
                headers={"Content-Type": "application/json"},
            )
            assert res.status_code == 400
            err = res.json()["error"]
            assert err["code"] == "bad_request"
            assert "Expecting value" not in err["message"]
            assert "JSON object" in err["message"]


def test_xss_payload_in_claim_renders_only_as_plain_text(tmp_path: Path) -> None:
    """XSS string `<img src=x onerror=alert(1)>` persists as data and UI uses textContent only."""
    xss = "<img src=x onerror=alert(1)>"
    settings = _make_settings(tmp_path, enable_demo=True, with_providers=False)
    frontend_dir = Path(__file__).resolve().parents[2] / "frontend"
    with MemoryStore(tmp_path / "xss.db") as store:
        app = create_app(settings=settings, store=store, frontend_dir=frontend_dir)
        with TestClient(app) as client:
            ing = client.post(
                "/ingest",
                json={
                    "text": f"api_service uses {xss} in production.",
                    "namespace": "demo_xss",
                    "context_tags": {"env": "prod"},
                    "mirror_naive": True,
                },
            )
            assert ing.status_code == 200
            ing_body = ing.json()
            assert ing_body["memory"] is not None
            assert xss in ing_body["memory"]["raw_text"]
            assert xss in ing_body["memory"]["object_value"]

            graph = client.get("/graph", params={"namespace": "demo_xss"})
            assert graph.headers["content-type"].startswith("application/json")
            assert any(xss in n["object_value"] for n in graph.json()["nodes"])

            decs = client.get("/decisions", params={"namespace": "demo_xss"})
            assert any(xss in d["input_text"] for d in decs.json()["decisions"])

            cmp_resp = client.get(
                "/compare/naive",
                params={"query": "api_service", "namespace": "demo_xss"},
            )
            cmp_data = cmp_resp.json()
            assert any(xss in m["memory"]["raw_text"] for m in cmp_data["memorymesh_results"])
            assert any(xss in n["raw_text"] for n in cmp_data["naive_results"])

            app_js = client.get("/app.js").text
            for sink in (
                "innerHTML",
                "outerHTML",
                "insertAdjacentHTML",
                "createContextualFragment",
                "document.write",
            ):
                assert sink not in app_js
            # Every UI rendering surface assigns text exclusively via textContent
            assert 'el("incoming-claim-text").textContent = ev.input_text' in app_js
            assert "headlineEl.textContent = headlineLines[0] || rawObj" in app_js
            assert (
                "if (text !== undefined && text !== null) node.textContent = String(text)" in app_js
            )
