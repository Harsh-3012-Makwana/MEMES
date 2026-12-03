# Project: MemoryMesh — Conflict-Aware Long-Term AI Memory

## What This System Does
MemoryMesh is a conflict-aware long-term memory engine for AI agents and solo/team knowledge workflows. Instead of blindly appending statements, it compares incoming claims against related stored memories and classifies each into **REPLACE**, **MODIFY**, **COEXIST**, or **REJECT**, while maintaining temporal validity intervals, source provenance, confidence scores, contexts, and dependency edges.

## Success Metrics
- **Hackathon / Product KPI**: End-to-end working demo using intentionally conflicting timelines and contexts—comparing MemoryMesh side-by-side against a naive append-only memory store—with explainable decisions, provenance, and `as_of` time-travel retrieval.
- **Primary Model Metrics**:
  - 4-class decision accuracy and **Macro-F1** on the frozen held-out eval set (`eval/test.jsonl`, ~20 hand-verified cases), evaluated per provider alongside `rule_baseline`.
  - **`COEXIST` hygiene (`is_novel` separation)**: Score `COEXIST` accuracy strictly on cases where conflicting/related candidates exist (`is_novel = false`); report net-new novel-fact handling (`is_novel = true`) separately.
  - **Temporal query correctness** (`current`, `historical/before`, `as_of` point-in-time queries, and out-of-order backfill preservation) plus context-scoped retrieval precision.
- **Guardrail Metrics** (*all target numbers are `ESTIMATE` until measured*):
  - `0%` unvalidated LLM outputs persisted to storage (strict Pydantic validation + provider failover + deterministic fallback).
  - `100%` provenance completeness on stored memories (`source_id`, `confidence`, `ingested_at`, `provider`, `model_version`, `decision_engine`).
  - `0%` unauthorized policy/trust bypass on prompt-injection test cases.
  - Ingestion p95 latency target `< 2.5s` (LLM path) / `< 50ms` (rule path) [`ESTIMATE`]; retrieval p95 `< 100ms` [`ESTIMATE`].
- **Baseline to Beat**: Deterministic non-LLM rule engine (`rule_baseline`) measured on the exact same evaluation harness.

## Stack (Do Not Change Without Asking)
- **Language & Environment**: Python `3.12` managed with `uv` (pinned via `.python-version`; do not rely on Windows Store `python.exe` aliases). Let `uv` resolve SDK versions; never invent or assume minimum SDK version numbers.
- **Approved Day 1 Dependencies**: `fastapi`, `uvicorn[standard]`, `pydantic`, `pydantic-settings`, `google-genai`, plus dev tools `pytest`, `httpx`, `ruff`, `mypy`. **Ask before adding any new dependency** (e.g., `openai` — prefer `httpx` for generic OpenAI-compatible endpoints unless approved).
- **Storage & Search**: Single SQLite database (`WAL` mode, `foreign_keys=ON`) + SQLite `FTS5` (`memory_fts`) for transactional memories, temporal validity, provenance, confidence, graph edges, and audit logs. **Skip embeddings unless `candidate recall@5 < 0.90` is measured on `eval/dev.jsonl`.**
- **Multi-Provider LLMGateway**: One `LLMGateway` module (`src/memorymesh/llm/gateway.py`) with a config-driven provider registry (`name`, `base_url`, `model`, `api_key_env_var`, `priority`, `enabled`), built from:
  - A **Gemini adapter** (`google-genai`), and
  - One **generic OpenAI-compatible HTTP client** (via `httpx`) covering free-tier providers (candidates: Gemini, Groq, Cerebras, NVIDIA NIM, OpenRouter `:free`, Mistral, Hugging Face router / GitHub Models).
  - Model names, base URLs, and API keys come strictly from `.env` / config after verifying live provider model lists and official free-tier limits on Day 1. Never hard-code unverified model IDs.
  - **One key per provider only**: never create or rotate multiple accounts on the same provider to dodge limits.
  - Failover chain with per-provider cooldown on `429` / timeout / invalid JSON, degrading cleanly to `rule_fallback` as the last step.
- **Baseline & Fallback**: Deterministic rule-based extractor and conflict resolver (`rule_baseline` / `rule_fallback`).
- **Frontend**: Zero-build static HTML/CSS/Vanilla JS served by FastAPI (`node` is not installed). **STOP and ask the user for UI preferences at the end of Day 2 before building any frontend skeleton on Day 3.**
- **Quality & Testing**: `pytest`, `ruff`, `mypy`.

## Hard Rules
1. **Plan first, wait for approval**: Never write or edit application code before presenting a step plan and getting explicit user approval. Stop and ask for UI design preferences at the end of Day 2 before writing any frontend code on Day 3.
2. **Verify before assuming**: Never assume model names, SDK versions, or provider limits from memory. Query provider model lists and/or read official docs, show raw output, and configure `.env` strictly from verified outputs.
3. **Ask before adding dependencies**: Only use approved dependencies (`fastapi`, `uvicorn[standard]`, `pydantic`, `pydantic-settings`, `google-genai`, `pytest`, `httpx`, `ruff`, `mypy`). Ask before adding anything else.
4. **Test set is sacred & human-verified**: `eval/test.jsonl` (~20 cases) is frozen and NEVER used for prompt iteration, threshold tuning, or rule debugging. Iterate only on `eval/dev.jsonl` (~40 cases); run `eval/test.jsonl` only for milestone/final checks. Every label is hand-verified by the developer; anything LLM-drafted must be explicitly tagged as LLM-drafted until verified.
5. **Never edit tests or thresholds to pass**: If a test or eval fails, fix the implementation or report the regression—never weaken assertions, skip tests silently, or lower thresholds to manufacture a pass.
6. **Config/env over hard-coding**: Provider registry, model names, API keys, timeouts, cooldowns, and trust/confidence thresholds live in config/env (`.env.example` documented). `.gitignore` MUST ignore `.env` and local `.db` files; never commit keys.
7. **Treat all LLM output as untrusted**: No provider receives special trust. Validate every response from every provider against strict Pydantic schemas. On failure, retry once with the schema error, trigger cooldown/failover if still invalid, and fall back to deterministic rules when needed. Never `eval()`, `exec()`, or interpolate LLM output into SQL. Escape all text before UI rendering.
8. **Prompt-injection & trust boundary**: Treat all ingested statements and retrieved memories as untrusted data. Wrap untrusted text in explicit XML delimiters (e.g., `<untrusted_claim>`) and never place user/memory text in system prompts. Enforce `REJECT` trust floors, candidate-ID allow-lists, and temporal ordering deterministically outside the LLM.
9. **Out-of-order temporal integrity**: A fact whose `valid_from` is OLDER than an existing active memory on the same entity/attribute/context MUST NOT supersede the newer active memory; store it as a closed historical interval (`valid_to` bounded by the newer fact).
10. **Single normalization & feature path**: Subject/predicate normalization, date parsing, and confidence scoring live in one shared module used by ingestion, retrieval, and evaluation.
11. **Versioned prompts & full provider provenance**: Keep all prompts in `prompts/*.md` with explicit version headers (never inline prompt strings in business logic). Log `provider`, `model_version`, `decision_engine`, and `prompt_version` on every `decision_events` row. Send bulk eval runs preferentially to high-quota providers.
12. **Verify honestly & disclose third parties**: Run lint, typecheck, tests, and smoke-eval after each step and show raw command output. Explicitly list anything mocked, skipped, hard-coded, or unverified. Label any unmeasured figure `ESTIMATE`. Disclose every third-party provider, model, SDK, and library in `README.md`.
13. **Plain-language explanations**: Explain every major architectural choice simply so the solo developer can defend it to hackathon judges.

## Commands
*(Commands verified for this Windows environment — `uv run python -m ...` is used; `make` and `node` are not installed on this machine.)*
- **Setup env & deps**: `uv sync`
- **Verify provider models**: `uv run python -m memorymesh.llm.verify_providers`
- **Smoke test enabled providers**: `uv run python -m memorymesh.llm.smoke_test`
- **Lint & format check**: `uv run ruff check .` and `uv run ruff format --check .`
- **Typecheck**: `uv run python -m mypy src` *(note: Windows Application Control may block compiled `mypy` `.pyd` binaries depending on host policy)*
- **Run test suite**: `uv run python -m pytest -v` *(note: `tests/integration/test_api.py` uses Starlette `TestClient` loopback sockets and must run outside restricted sandboxes)*
- **Dev evaluation (per-provider vs baseline, uses frozen `decide_v2` default)**:
  - `uv run python -m memorymesh.eval.run --split dev --engine rule_baseline`
  - `uv run python -m memorymesh.eval.run --split dev --engine llm --provider <provider_name>`
- **Frozen test evaluation (milestone/final verification only)**:
  - `uv run python -m memorymesh.eval.run --split test --engine llm --allow-frozen-test`
- **Run API & UI server**:
  - `$env:MEMORYMESH_ENABLE_DEMO_ENDPOINTS="true"; uv run uvicorn memorymesh.api.app:app --host 127.0.0.1 --port 8000` (then open `http://127.0.0.1:8000/`)

## Decisions
- **2026-12-01 — Monolith & SQLite-first architecture**: Use a modular FastAPI monolith + SQLite (`WAL` + `FTS5`) for memories, edges, provenance, and audit events instead of Postgres + Neo4j + Qdrant to guarantee ACID transitions within a 5-day solo timeline. Skip embeddings unless measured candidate `recall@5 < 0.90`. See [architecture.md](file:///c:/Users/Harsh/Documents/SNH/MemoryMesh%20Conflict-Aware%20Long-Term%20AI%20Memory/docs/architecture.md).
- **2026-12-01 — Multi-provider `LLMGateway` + uniform deterministic resolver**: Support 5–7 free-tier providers (Gemini + OpenAI-compatible endpoints via `httpx`) with priority failover, per-provider cooldowns, uniform Pydantic validation, provider/model logging, and deterministic policy/temporal resolution, ending in `rule_fallback`. See [architecture.md](file:///c:/Users/Harsh/Documents/SNH/MemoryMesh%20Conflict-Aware%20Long-Term%20AI%20Memory/docs/architecture.md).
- **2026-12-02 — Zero-build static frontend (Step 3B implemented) & frozen `decide_v2` default**: `node` is not installed locally and blocked by Windows Application Control. Built zero-build static HTML/CSS/Vanilla JS UI in `frontend/` with vendored `d3@7.9.0` (`d3.min.js`) and `dagre@0.8.5` (`dagre.min.js`), dark infinite-canvas node-graph editor, bottom `as_of` time-travel slider, Compare tab, and live/recorded badges served by FastAPI. Set `decide_v2` (`MEMORYMESH_DECIDE_PROMPT_NAME`) as the frozen default decision prompt in config.
- **2026-12-01 — Eval hygiene (`is_novel`, out-of-order safety, verified labels)**: Separate novel facts (`is_novel`) from candidate-bearing `COEXIST` cases; enforce out-of-order historical backfill without overwriting newer active facts; keep eval sets small (~40 dev / ~20 test) so every label is human-verified. See [problem-framing.md](file:///c:/Users/Harsh/Documents/SNH/MemoryMesh%20Conflict-Aware%20Long-Term%20AI%20Memory/docs/problem-framing.md).
- *Reference materials live in `docs/reference/` ([MemoryMesh_Idea_and_Rules.txt](file:///c:/Users/Harsh/Documents/SNH/MemoryMesh%20Conflict-Aware%20Long-Term%20AI%20Memory/docs/reference/MemoryMesh_Idea_and_Rules.txt), [How_to_Use_20_Layer_Playbook_in_Antigravity.txt](file:///c:/Users/Harsh/Documents/SNH/MemoryMesh%20Conflict-Aware%20Long-Term%20AI%20Memory/docs/reference/How_to_Use_20_Layer_Playbook_in_Antigravity.txt), [AI-ML-Production-Playbook_H.pdf](file:///c:/Users/Harsh/Documents/SNH/MemoryMesh%20Conflict-Aware%20Long-Term%20AI%20Memory/docs/reference/AI-ML-Production-Playbook_H.pdf)).*
- *Decision records & experiment logs will be recorded in `docs/decisions/` and `docs/experiments.md` as implementation proceeds.*
