# Post-Freeze Changes (`after pre-test-freeze`)

The evaluated system used for the frozen benchmark numbers is tagged **`pre-test-freeze`** (`bfafdb9`), and the frozen report ([docs/evaluation-report.md](evaluation-report.md)) was committed in `8f37a7a`.  
**Frozen files never modified after `pre-test-freeze`:** `eval/test.jsonl`, `eval/test.sha256`, `prompts/extract_v1.md`, `prompts/decide_v2.md`, `src/memorymesh/engine/policy.py` *(decision logic)*, and `src/memorymesh/eval/run.py`.

Below is every post-freeze engineering, evaluation, documentation, and deployment addition in chronological order.

---

## Committed Post-Freeze Milestones

- **`06d6a46` (`tag: post-test-conflicts`) — REJECT Conflict Provenance & 7th Demo Step**:
  - `resolve_decision()` records `conflicting_memory_ids` and a one-line `conflict_reason` on `decision_events` (with idempotent SQLite schema migration in `store.py` + `schema.sql`) whenever a rejected claim conflicts with an active memory on matching subject/predicate, overlapping context, and differing value.
  - Added plain-text UI `"Conflicts with"` provenance badges and links on `#/decisions`, `#/ingest` (with `"View in graph"` focus), and inspector panels.
  - Added Step 7 (`trust=0.50` stale claim `"api_service's python_version is Python 3.10 in production."`) to the scripted demo timeline (Steps 1–6 unchanged).
- **`d152a92`, `d36ad4a`, `005ecd3`, `9a7ff49`, `915ac9c` — Interactive Zero-Build Frontend & Deterministic Showcase**:
  - Built the zero-build static HTML/CSS/Vanilla JS UI served by FastAPI (`frontend/`) using vendored `d3@7.9.0` and `dagre@0.8.5`, with hash routes (`#/graph`, `#/ingest`, `#/timeline`, `#/decisions`, `#/memories`, `#/compare`, `#/results`, `#/providers`), `as_of` time-travel slider, and side-by-side Naive vs MemoryMesh comparison.
  - Added deterministic `POST /demo/showcase` (`demo_showcase*`) and fixed SQLite write-lock serialization races on concurrent demo resets/seeds.
- **`f1ad7d1` — Naive Baseline Comparison (`append-all` & `last-write-wins`)**:
  - Added [eval/baseline_comparison.py](../eval/baseline_comparison.py) -> [eval/results/baseline_comparison.json](../eval/results/baseline_comparison.json) evaluating naive `append-all` and `last-write-wins` (bypassing `policy_guard`) alongside `always_coexist`, `rule_baseline`, and cached `MemoryMesh` runs on both `dev` (`40` cases, `10` QA) and frozen `test` (`20` cases, `3` QA).
  - Documented full results, scoring notes, and honest failure cases in [docs/experiments.md](experiments.md#post-freeze-baseline-comparison).
- **`9360e51` — Ingest Calls/Latency Measurement & Scalability Docs**:
  - Added [eval/measure_ingest_latency.py](../eval/measure_ingest_latency.py) -> [eval/results/ingest_latency_measurement.json](../eval/results/ingest_latency_measurement.json) measuring exact local vs live Groq/Gemini LLM call counts and wall-clock latency per ingest path.
  - Documented SQLite concurrency, namespace boundaries, Postgres + `pgvector` migration path, and measured bottlenecks in [docs/scalability.md](scalability.md).
- **`a9b5c79`, `6124b9b` — Hash-Keyed LLM Record/Replay & UI Pill**:
  - Added [src/memorymesh/llm/replay.py](../src/memorymesh/llm/replay.py) implementing `MEMORYMESH_REPLAY=true` (SHA-256 of `(stage, prompt_version, canonical_input)` with candidate ID templating and explicit `ReplayCacheMissError` / HTTP `503 replay_cache_miss` on cache miss) and `MEMORYMESH_RECORD=true` to regenerate fixtures from live LLM runs.
  - Committed real recorded Groq/Gemini outputs for the scripted demo in [fixtures/llm_replay/demo_fixtures.json](../fixtures/llm_replay/demo_fixtures.json) (`11` entries), exposed `replay_mode` on `/health`, and added the **`Replay mode`** pill (`#pill-replay`) in the UI header.
- **`6efe576` — Render Free-Tier Deployment Config**:
  - Added [Dockerfile](../Dockerfile), [.dockerignore](../.dockerignore), [render.yaml](../render.yaml), and [DEPLOY.md](../DEPLOY.md), defaulting deployed containers to `MEMORYMESH_REPLAY=true`, `/health` checks, `plan: free`, and `demo*` namespace restrictions on demo routes.

---

## Reference Docs & Windows Environment Notes

- **Problem framing & architecture**: [docs/problem-framing.md](problem-framing.md), [docs/architecture.md](architecture.md), [docs/requirements-traceability.md](requirements-traceability.md).
- **Windows test & typecheck notes**:
  - `uv run python -m pytest -v` requires running outside restricted sandboxes because `tests/integration/test_api.py` and `tests/integration/test_replay_api.py` use Starlette `TestClient` loopback sockets.
  - On Windows hosts enforcing strict Application Control policy, `uv run python -m mypy src` can fail to load compiled `.pyd` binaries (`ImportError: DLL load failed while importing internal: An Application Control policy has blocked this file`).
