# AI Usage Disclosure

This file separates **(1) AI tools used during software development** from **(2) external LLM APIs used at runtime by MemoryMesh**, plus the automated verification gates used to check every change.

---

## 1. AI Coding Workflow & Development Tools

- **Coding Assistant Tools Used (Free Tier Only)**:
  - **Google Antigravity** *(free tier)* (`AGENTS.md` project guardrails and `docs/reference/How_to_Use_20_Layer_Playbook_in_Antigravity.txt` workflow)
  - **Claude** (Anthropic, *free tier — not a paid plan*)
- **Specific Model / Version Details**: `TODO: Add exact model versions used across sessions if required by submission guidelines.`
- **Scope of AI Assistance in Repository Artifacts**:
  - Scaffolding, refactoring, and writing modules across `src/memorymesh/`, `frontend/`, `eval/`, `tests/`, and documentation (`README.md`, `DEPLOY.md`, `docs/`), bounded by the rules in [AGENTS.md](AGENTS.md) (plan-before-code, no unverified model names or synthetic benchmark numbers, no edits to frozen evaluation labels/prompts/policy logic after `pre-test-freeze`).
  - Test generation, fixture recording scripts, and post-freeze baseline comparison scripts under human-approved constraints.
- **Human-Verified Benchmark Data**:
  - `eval/dev.jsonl` (`40` cases, `10` queries) and `eval/test.jsonl` (`20` cases, `3` queries, integrity hash tracked in `eval/test.sha256`) were hand-verified prior to `pre-test-freeze` (`bfafdb9`). Post-freeze scripts ([eval/baseline_comparison.py](eval/baseline_comparison.py), [eval/measure_ingest_latency.py](eval/measure_ingest_latency.py)) execute reproducible code against those datasets and live provider keys without inventing numbers.

---

## 2. Runtime LLM Providers Inside MemoryMesh

MemoryMesh optionally calls external free-tier LLM APIs (one key per provider via `.env`) strictly as **untrusted proposal generators** for two JSON-validated stages (`extract_v1` and `decide_v2`), never allowing raw model outputs to mutate SQLite without Pydantic validation and deterministic `policy_guard` checks:

| Provider | SDK / Transport | Verified Role / Status in Repo |
| :--- | :--- | :--- |
| **Google Gemini** | Official `google-genai` SDK | Active primary/failover provider; `gemini-3.5-flash-lite` scored `19/20 (0.9500)` on frozen `eval/test.jsonl` and recorded Step 3–7 fixtures in [fixtures/llm_replay/demo_fixtures.json](fixtures/llm_replay/demo_fixtures.json). |
| **Groq** | Generic OpenAI-compatible HTTP client via `httpx` | Active primary/failover provider; `openai/gpt-oss-120b` scored `38/40 (0.9500)` on `eval/dev.jsonl`, `15/20 (0.7500)` on frozen `eval/test.jsonl`, and recorded Step 1–2 fixtures. |
| **Cerebras**, **OpenRouter** (`:free`) | Generic OpenAI-compatible HTTP client via `httpx` | Supported via config-driven registry in [src/memorymesh/config.py](src/memorymesh/config.py) and `.env`. |
| **NVIDIA NIM**, **Mistral AI**, **Hugging Face Router**, **GitHub Models** | Generic OpenAI-compatible HTTP client via `httpx` | Probed and disabled in default failover chain due to measured failures/billing limits (`nemotron` timeouts/truncation; Mistral/HF HTTP `402` zero credits; GitHub Models retired). |
| **Offline Deterministic & Replay Paths** | Zero external LLM calls | `rule_fallback` / `rule_baseline` (regex + policy guard); **Deterministic Showcase** (`/demo/showcase`, `0` LLM calls); and **`MEMORYMESH_REPLAY=true`** hash-keyed replay fixtures (`0` API keys, `0` network, failing explicitly with `503 replay_cache_miss` on uncached claims). |

---

## 3. Verification & Quality Gates Applied

Every change and LLM proposal passes independent automated checks:
1. **Linting & formatting**: `uv run ruff check .` and `uv run ruff format --check .` (`line-length = 100`, strict lint rules `E, F, I, N, UP, B, SIM`).
2. **Static type checking**: `uv run python -m mypy src` configured in `strict = true` mode in `pyproject.toml` *(note: blocked locally when Windows Application Control blocks mypy compiled `.pyd` binaries; always attempted and reported openly)*.
3. **Automated test suite**: `uv run python -m pytest -v` (`104` tests covering config/secret redaction, normalization/backfill dates, `policy_guard` security & out-of-order rules, adapter mocks, failover cooldowns, FastAPI endpoints, XSS/HTML safety, deterministic showcase, record/replay cache hit/miss, and deployment defaults).
4. **Runtime schema & policy boundary**: Strict Pydantic schema checks (`ExtractedClaim`, `ConflictDecisionProposal`) with retry-once on JSON errors, XML delimiter isolation (`<untrusted_claim>`), trust threshold (`< 0.35` reject + `0.25` override protection), candidate-ID allow-lists, and out-of-order temporal interval enforcement in Python outside any LLM.
5. **Frozen test integrity**: `eval/test.sha256` hash verification on frozen held-out data (`eval/test.jsonl`).

---

## 4. What I Decided Myself

- **Architecture & problem scope**: `TODO: Describe your core problem framing, why you chose SQLite + WAL + FTS5 over a distributed stack, and key domain trade-offs.`
- **Policy rules & conflict definitions**: `TODO: Describe the decisions you authored/approved for REPLACE / MODIFY / COEXIST / REJECT semantics, trust floors, and out-of-order historical backfill.`
- **Evaluation datasets & label verification**: `TODO: Describe how you created and hand-verified eval/dev.jsonl and frozen eval/test.jsonl.`
- **UI/UX & hackathon demo choices**: `TODO: Describe your visual design feedback, scripted showcase choices, and final prioritization decisions.`
