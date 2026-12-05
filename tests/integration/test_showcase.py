"""Integration tests for deterministic scripted showcase and concurrent demo stability."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from memorymesh.api.app import create_app
from memorymesh.config import Settings
from memorymesh.db.store import MemoryStore
from memorymesh.llm.gateway import LLMGateway


class _ExplodingLlmAdapter:
    """Adapter that fails immediately if showcase ever attempts a live LLM call."""

    def complete(self, **kwargs: object) -> object:
        raise AssertionError(f"Showcase must never invoke LLM adapters: {kwargs}")


def _offline_settings(
    tmp_path: Path, *, enable_demo: bool = True, groq_key: str | None = None
) -> Settings:
    return Settings(
        _env_file=None,
        MEMORYMESH_DB_PATH=str(tmp_path / "showcase.db"),
        MEMORYMESH_RUNS_DIR=str(tmp_path / "runs"),
        MEMORYMESH_ENABLE_DEMO_ENDPOINTS=enable_demo,
        MEMORYMESH_RATE_LIMIT_INGEST_PER_MIN=1,
        MEMORYMESH_RATE_LIMIT_QUERY_PER_MIN=1,
        MEMORYMESH_DAILY_LLM_CALL_CAP=1,
        GROQ_API_KEY=groq_key,
        GEMINI_API_KEY=None,
        CEREBRAS_API_KEY=None,
        NVIDIA_API_KEY=None,
        OPENROUTER_API_KEY=None,
        MISTRAL_API_KEY=None,
        GITHUB_TOKEN=None,
    )


def test_showcase_endpoint_gating_and_namespace_restriction(tmp_path: Path) -> None:
    """/demo/showcase obeys demo gating (403) and demo* namespace allow-list (400)."""
    disabled = _offline_settings(tmp_path, enable_demo=False)
    with MemoryStore(tmp_path / "gated.db") as store:
        app = create_app(settings=disabled, store=store)
        with TestClient(app) as client:
            resp = client.post("/demo/showcase", json={"namespace": "demo_showcase"})
            assert resp.status_code == 403
            assert resp.json()["error"]["code"] == "demo_endpoints_disabled"

    enabled = _offline_settings(tmp_path, enable_demo=True)
    with MemoryStore(tmp_path / "ns.db") as store2:
        app2 = create_app(settings=enabled, store=store2)
        with TestClient(app2) as client2:
            bad = client2.post("/demo/showcase", json={"namespace": "production"})
            assert bad.status_code == 400
            assert bad.json()["error"]["code"] == "bad_request"


def test_showcase_real_sqlite_states_edges_and_honest_labels(tmp_path: Path) -> None:
    """/demo/showcase seeds all legend nodes/edges via real policy + SQLite without LLM calls."""
    settings = _offline_settings(tmp_path, enable_demo=True, groq_key="gsk_test_unused")
    recorded_path = tmp_path / "runs" / "demo_recorded.json"
    runs_dir = tmp_path / "runs"
    exploding = _ExplodingLlmAdapter()
    gateway = LLMGateway(
        settings=settings,
        gemini_adapter=exploding,  # type: ignore[arg-type]
        openai_adapter=exploding,  # type: ignore[arg-type]
        runs_dir=runs_dir,
    )

    with MemoryStore(tmp_path / "showcase_real.db") as store:
        app = create_app(
            settings=settings,
            store=store,
            gateway=gateway,
            recorded_demo_path=recorded_path,
        )
        # Run twice back-to-back under ingest_rpm=1: proves un-rate-limited and reset-first
        with TestClient(app) as client:
            assert app.router is not None
            r1 = client.post("/demo/showcase", json={"namespace": "demo_showcase"})
            r2 = client.post("/demo/showcase", json={"namespace": "demo_showcase"})
            assert r1.status_code == 200
            assert r2.status_code == 200

            body = r2.json()
            assert body["namespace"] == "demo_showcase"
            assert body["mode_label"] == "SCRIPTED SHOWCASE (no live LLM)"
            assert body["recorded_run"] is False
            assert len(body["steps"]) == 7

            # Never writes demo_recorded.json or gateway run jsonl logs
            assert not recorded_path.exists()
            assert list(runs_dir.glob("*.jsonl")) == []

            for step_item in body["steps"]:
                ev = step_item["response"]["decision_event"]
                mem = step_item["response"]["memory"]
                assert ev["provider"] == "none"
                assert ev["decision_engine"] != "llm"
                if step_item["step"] == 6:
                    assert ev["decision"] == "REJECT"
                    assert ev["decision_engine"] == "policy_guard"
                    assert mem is None
                else:
                    assert ev["decision_engine"] == "scripted_showcase"
                    assert ev["model_version"] == "scripted"
                    assert ev["prompt_version"] == "none"
                    assert mem is not None
                    assert mem["extraction_engine"] == "scripted_showcase"
                    assert mem["extraction_provider"] == "none"
                    assert mem["model_version"] == "scripted"
                    assert mem["prompt_version"] == "none"

            graph = client.get("/graph", params={"namespace": "demo_showcase"}).json()
            nodes = graph["nodes"]
            edges = graph["edges"]
            assert len(nodes) == 6

            by_obj = {n["object_value"]: n for n in nodes}
            assert by_obj["Ahmedabad"]["status"] == "superseded"
            assert by_obj["Ayodhya"]["status"] == "modified"
            assert by_obj["Ayodhya-flat"]["status"] == "active"
            assert by_obj["Harsh"]["status"] == "active"
            assert by_obj["Harsh"]["subject_key"] == "courier_service"
            assert by_obj["Harsh"]["predicate_key"] == "depends_on"
            assert by_obj["Dwarka"]["status"] == "active"
            assert by_obj["KYC-Ahmedabad"]["status"] == "active"

            # courier_service depends on superseded Ahmedabad -> flagged impacted
            assert by_obj["Harsh"]["id"] in graph["impacted_memory_ids"]

            # All 5 persistent relation types present with expected endpoints
            edge_tuples = {
                (e["relation_type"], e["from_memory_id"], e["to_memory_id"]) for e in edges
            }
            assert (
                "DEPENDS_ON",
                by_obj["Harsh"]["id"],
                by_obj["Ahmedabad"]["id"],
            ) in edge_tuples
            assert (
                "SUPERSEDES",
                by_obj["Ayodhya"]["id"],
                by_obj["Ahmedabad"]["id"],
            ) in edge_tuples
            assert (
                "MODIFIES",
                by_obj["Ayodhya-flat"]["id"],
                by_obj["Ayodhya"]["id"],
            ) in edge_tuples
            assert (
                "COEXISTS_WITH",
                by_obj["Dwarka"]["id"],
                by_obj["Ayodhya-flat"]["id"],
            ) in edge_tuples
            assert (
                "CONTRADICTS",
                by_obj["KYC-Ahmedabad"]["id"],
                by_obj["Ayodhya-flat"]["id"],
            ) in edge_tuples

            decisions = client.get("/decisions", params={"namespace": "demo_showcase"}).json()
            assert decisions["count"] == 7

            reset_resp = client.post("/demo/reset", json={"namespace": "demo_showcase"})
            assert reset_resp.status_code == 200
            after_graph = client.get("/graph", params={"namespace": "demo_showcase"}).json()
            assert after_graph["nodes"] == []
            assert after_graph["edges"] == []


def test_concurrent_demo_seed_reset_and_graph_reads_do_not_500(tmp_path: Path) -> None:
    """Overlapping /demo/seed, /demo/reset, /graph, and /timeline never raise SQLite 500s."""
    settings = _offline_settings(tmp_path, enable_demo=True)
    with MemoryStore(tmp_path / "concurrent.db") as store:
        app = create_app(
            settings=settings,
            store=store,
            recorded_demo_path=tmp_path / "missing_recorded.json",
        )
        with TestClient(app) as client:
            failures: list[tuple[int, int, str]] = []

            def worker(idx: int) -> None:
                op = idx % 4
                if op == 0:
                    res = client.post(
                        "/demo/seed",
                        json={"namespace": "demo", "use_recorded": False},
                    )
                elif op == 1:
                    res = client.post("/demo/reset", json={"namespace": "demo"})
                elif op == 2:
                    res = client.get("/graph", params={"namespace": "demo"})
                else:
                    res = client.get("/timeline", params={"namespace": "demo"})
                if res.status_code != 200:
                    failures.append((idx, res.status_code, res.text))

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(worker, range(32)))

            assert failures == []


def test_frontend_showcase_contract() -> None:
    """Verify static frontend showcase controls, honest badges, and safe DOM rendering."""
    root = Path(__file__).resolve().parents[2] / "frontend"
    html = (root / "index.html").read_text(encoding="utf-8")
    js = (root / "app.js").read_text(encoding="utf-8")
    css = (root / "styles.css").read_text(encoding="utf-8")

    for req_id in (
        'id="btn-demo-showcase"',
        'id="btn-demo-showcase-reset"',
        'id="btn-empty-showcase"',
        'id="graph-showcase-badge"',
    ):
        assert req_id in html

    assert "/demo/showcase" in js
    assert "SCRIPTED SHOWCASE (no live LLM)" in js
    assert "Contested" in js
    assert "depends on" in js
    assert "innerHTML" not in js
    assert ".badge-showcase" in css
    assert ".badge-contested" in css
