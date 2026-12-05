"""Verification tests for Render free-tier deployment config and defaults."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from memorymesh.api.app import create_app
from memorymesh.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_deployment_files_enforce_replay_free_tier_and_health_check() -> None:
    """Dockerfile, render.yaml, .dockerignore, and DEPLOY.md match safe replay defaults."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    render_yaml = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    deploy_md = (REPO_ROOT / "DEPLOY.md").read_text(encoding="utf-8")

    assert "FROM python:3.12-slim" in dockerfile
    assert "MEMORYMESH_REPLAY=true" in dockerfile
    assert "MEMORYMESH_RECORD=false" in dockerfile
    assert "MEMORYMESH_ENABLE_DEMO_ENDPOINTS=true" in dockerfile
    assert "/app/fixtures/llm_replay/demo_fixtures.json" in dockerfile
    assert "/health" in dockerfile
    assert "uvicorn memorymesh.api.app:app" in dockerfile
    assert "${PORT:-8000}" in dockerfile

    assert "plan: free" in render_yaml
    assert "runtime: docker" in render_yaml
    assert "healthCheckPath: /health" in render_yaml
    assert "MEMORYMESH_REPLAY" in render_yaml

    assert ".env" in dockerignore
    assert "*.db" in dockerignore
    assert "runs/" in dockerignore
    assert "fixtures" not in dockerignore

    assert "MEMORYMESH_REPLAY=true" in deploy_md
    assert "/health" in deploy_md
    assert "demo*" in deploy_md


def test_deployed_env_defaults_lock_demo_namespace_and_serve_health(tmp_path: Path) -> None:
    """App configured with Render env defaults serves /health, demo*, and blocks non-demo."""
    settings = Settings(
        _env_file=None,
        MEMORYMESH_ENV="production",
        MEMORYMESH_REPLAY=True,
        MEMORYMESH_RECORD=False,
        MEMORYMESH_REPLAY_FIXTURES_PATH=str(REPO_ROOT / "fixtures/llm_replay/demo_fixtures.json"),
        MEMORYMESH_ENABLE_DEMO_ENDPOINTS=True,
        MEMORYMESH_ENABLE_API_DOCS=False,
        MEMORYMESH_DB_PATH=str(tmp_path / "deployed.db"),
    )
    app = create_app(settings=settings, recorded_demo_path=tmp_path / "missing_demo_recorded.json")

    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["replay_mode"] is True

        seed_ok = client.post("/demo/seed", json={"namespace": "demo", "reset": True})
        assert seed_ok.status_code == 200

        forbidden = client.post("/demo/seed", json={"namespace": "production", "reset": True})
        assert forbidden.status_code == 400
        assert forbidden.json()["error"]["code"] == "bad_request"
