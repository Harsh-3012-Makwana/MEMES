"""Integration tests for FastAPI MEMORYMESH_REPLAY=true mode and UI badge."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from memorymesh.api.app import create_app
from memorymesh.config import Settings
from memorymesh.demo import build_demo_script
from memorymesh.llm.replay import DEFAULT_REPLAY_FIXTURES_PATH


def _clear_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "CEREBRAS_API_KEY",
        "NVIDIA_API_KEY",
        "OPENROUTER_API_KEY",
        "MISTRAL_API_KEY",
        "GITHUB_TOKEN",
        "GITHUB_MODELS_API_KEY",
        "MEMORYMESH_REPLAY",
        "MEMORYMESH_RECORD",
    ):
        monkeypatch.delenv(var, raising=False)


def _replay_settings(db_path: Path) -> Settings:
    overrides: dict[str, Any] = {
        "_env_file": None,
        "MEMORYMESH_DB_PATH": str(db_path),
        "MEMORYMESH_ENABLE_DEMO_ENDPOINTS": True,
        "MEMORYMESH_REPLAY": True,
        "MEMORYMESH_RECORD": False,
        "MEMORYMESH_REPLAY_FIXTURES_PATH": str(DEFAULT_REPLAY_FIXTURES_PATH),
        "GEMINI_API_KEY": None,
        "GEMINI_ENABLED": False,
        "GROQ_API_KEY": None,
        "GROQ_ENABLED": False,
        "CEREBRAS_API_KEY": None,
        "CEREBRAS_ENABLED": False,
        "NVIDIA_API_KEY": None,
        "NVIDIA_ENABLED": False,
        "OPENROUTER_API_KEY": None,
        "OPENROUTER_ENABLED": False,
        "MISTRAL_API_KEY": None,
        "MISTRAL_ENABLED": False,
        "GITHUB_TOKEN": None,
        "GITHUB_ENABLED": False,
    }
    return Settings(**overrides)


def test_replay_mode_health_badge_seed_manual_steps_and_cache_miss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In replay mode: zero-key demo passes, UI shows Replay mode pill, cache miss returns 503."""
    _clear_provider_env(monkeypatch)
    app = create_app(
        settings=_replay_settings(tmp_path / "replay_api.db"),
        recorded_demo_path=tmp_path / "nonexistent_demo_recorded.json",
    )

    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        h_data = health.json()
        assert h_data["status"] == "ok"
        assert h_data["replay_mode"] is True
        assert h_data["record_mode"] is False

        index_resp = client.get("/")
        assert index_resp.status_code == 200
        assert 'id="pill-replay"' in index_resp.text
        assert "Replay mode" in index_resp.text

        js_resp = client.get("/app.js")
        assert js_resp.status_code == 200
        assert "pill-replay" in js_resp.text
        assert "replay_mode" in js_resp.text

        # Seed the 7-step demo even when runs/demo_recorded.json does not exist.
        seed = client.post(
            "/demo/seed",
            json={"namespace": "demo", "use_recorded": True, "reset": True},
        )
        assert seed.status_code == 200
        s_data = seed.json()
        assert s_data["recorded_run"] is True
        assert "replay" in s_data["mode_label"].lower()
        assert len(s_data["steps"]) == 7

        # Manual step-by-step /ingest through the same 7 script prompts also replays cleanly.
        manual_ns = "demo_steps"
        for spec in build_demo_script(manual_ns):
            payload = spec.request.model_dump()
            r_step = client.post("/ingest", json=payload)
            assert r_step.status_code == 200, f"Step {spec.step} failed: {r_step.text}"

        # Uncached statement must fail loudly with HTTP 503 and explicit replay_cache_miss error.
        miss = client.post(
            "/ingest",
            json={
                "text": "Uncached statement xyz987 that is not in fixtures.",
                "namespace": "demo",
            },
        )
        assert miss.status_code == 503
        err_data = miss.json()
        assert err_data["error"]["code"] == "replay_cache_miss"
        assert "replay cache miss" in err_data["error"]["message"].lower()
