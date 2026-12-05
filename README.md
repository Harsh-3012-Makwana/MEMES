# MemoryMesh — Conflict-Aware Long-Term AI Memory

MemoryMesh is a conflict-aware memory engine for AI agents. Instead of blindly appending statements, it compares incoming claims against stored memories and classifies each into **REPLACE**, **MODIFY**, **COEXIST**, or **REJECT**, while tracking temporal validity intervals, source provenance, confidence, contexts, and dependencies.

> **Status**: Day 3 Interactive UI + Frozen `decide_v2` Default Prompt (`extract_v1` + `decide_v2`). See [AGENTS.md](AGENTS.md), [docs/problem-framing.md](docs/problem-framing.md), [docs/architecture.md](docs/architecture.md), [docs/experiments.md](docs/experiments.md), [docs/evaluation-report.md](docs/evaluation-report.md), [docs/requirements-traceability.md](docs/requirements-traceability.md), and reference materials in [docs/reference/MemoryMesh_Idea_and_Rules.txt](docs/reference/MemoryMesh_Idea_and_Rules.txt), [docs/reference/How_to_Use_20_Layer_Playbook_in_Antigravity.txt](docs/reference/How_to_Use_20_Layer_Playbook_in_Antigravity.txt), and [docs/reference/AI-ML-Production-Playbook_H.pdf](docs/reference/AI-ML-Production-Playbook_H.pdf).

> **Post-Test Additions *(added after the frozen test run — evaluated code: tag `pre-test-freeze` (`bfafdb9`), frozen report: commit `8f37a7a`; cite this change's new commit hash once committed)***:
> - **REJECT conflict provenance**: `resolve_decision()` (`policy.py`) now records `conflicting_memory_ids` and a one-line `conflict_reason` on `decision_events` (idempotent SQLite migration in `store.py` + `schema.sql`) when a rejected claim conflicts with an active memory (same subject/predicate, non-disjoint context, differing value).
> - **Plain-text UI `"Conflicts with"` surfacing**: Displayed on Decision Cards (`#/decisions`), Last Ingest Result (`#/ingest`, with `"View in graph"` jumping to the conflicting active node), and Node Inspector / Memories detail panels.
> - **7th scripted demo step**: Added medium-trust (`0.50`) claim `"api_service's python_version is Python 3.10 in production."` after the Python 3.12 replace (Steps 1–6 unchanged).
> - **Predicate alias normalization *(added after the frozen test run (this commit))***: `canonical_predicate()` (`src/memorymesh/normalize.py`) maps a deliberate limited list of location synonyms (`residence`, `lives_in`, `home_city`, `city`, `based_in`, `current_location`, `living_in` -> `location`) across ingestion, candidate lookup, policy backfill, and retrieval.

## Setup (Windows / Cross-Platform via `uv`)

1. Copy `.env.example` to `.env` (never commit `.env`):
   ```powershell
   Copy-Item .env.example .env
   ```
2. Install pinned Python 3.12 dependencies:
   ```powershell
   uv sync
   ```
3. Verify which providers and live model IDs are accessible with your keys:
   ```powershell
   uv run python -m memorymesh.llm.verify_providers
   ```
4. Populate verified model IDs and `*_ENABLED=true` in `.env` from the command output above.

## Running the Server & Interactive UI

Enable the demo endpoints (`demo*` namespaces only) and start FastAPI + static UI:
```powershell
$env:MEMORYMESH_ENABLE_DEMO_ENDPOINTS="true"
uv run uvicorn memorymesh.api.app:app --host 127.0.0.1 --port 8000
```
Open in your browser:
- `http://127.0.0.1:8000/`

*(Or run read-only / custom-namespace mode without demo seed/reset routes by omitting `MEMORYMESH_ENABLE_DEMO_ENDPOINTS=true`.)*

## Quality Checks

```powershell
uv run ruff check .
uv run ruff format --check .
uv run python -m mypy src
uv run python -m pytest -v
```

> **Windows Environment Notes**:
> - `uv run python -m pytest -v` requires running outside restricted terminal sandboxes so Starlette `TestClient` loopback sockets can bind inside `tests/integration/test_api.py`.
> - On hosts with strict Windows Application Control policies, `mypy`'s compiled `.pyd` binaries may be blocked (`ImportError: DLL load failed ... Application Control policy`).

## Known Limitations

- **Attribute / predicate drift *(added after the frozen test run (this commit))***: predicate synonyms handled via a small alias table; other attribute drift can still prevent linking.
- **Explicit end-date hints**: `ExtractedClaim.valid_to_text` is not automatically closed upfront; intervals close on `REPLACE`, `MODIFY`, or out-of-order backfill.
- **Lexical retrieval**: candidate lookup and retrieval use normalized `subject_key` + SQLite `FTS5` without vector embeddings (`Recall@5` exceeded `0.90` on `dev`).

## Third-Party Technologies, SDKs, Providers & Disclosures

*(Updated continuously as verified during implementation.)*

### Python Libraries & Tooling
- **FastAPI** & **Uvicorn** — HTTP API serving and ASGI runtime
- **Pydantic** & **pydantic-settings** — Schema validation and environment configuration
- **google-genai** — Official Google Gemini Python SDK
- **httpx** — HTTP client for OpenAI-compatible provider endpoints and tests
- **SQLite (`sqlite3` stdlib + FTS5)** — Embedded transactional storage and full-text candidate search
- **pytest**, **ruff**, **mypy** — Testing, linting/formatting, and static type checking

### Vendored Frontend Libraries (`frontend/vendor/`, Zero Node Build)
| Package | Version | License | File | Bytes | SHA-256 |
| :--- | :--- | :--- | :--- | ---: | :--- |
| `d3` | `7.9.0` | `ISC` | [frontend/vendor/d3.min.js](frontend/vendor/d3.min.js) | 279706 | `f2094bbf6141b359722c4fe454eb6c4b0f0e42cc10cc7af921fc158fceb86539` |
| `dagre` | `0.8.5` | `MIT` | [frontend/vendor/dagre.min.js](frontend/vendor/dagre.min.js) | 283803 | `62eb9787ccfdbdf4148d4d99d31dbf9ee4770eafee81e637d759b52aac22cd51` |

### External LLM API Providers (Configured via `.env`, One Key per Provider)
- **Google Gemini API** (`google-genai`)
- **Groq**, **OpenRouter** (`:free`), **Cerebras** (via generic OpenAI-compatible HTTP client)
- **NVIDIA NIM** — *Supported, not usable with the tested model* (`nvidia/nemotron-3.5-lightning-30b-a3b` failed 100/101 stage calls via timeouts/truncation in dev eval; disabled in the default failover chain).
- **Mistral AI** & **Hugging Face Router** — *Unavailable on free tier* (live probes returned HTTP `402` Payment Required / zero credits; disabled).
- **GitHub Models** — *Retired* (`retired July 30, 2026, catalog returns a static OK stub`; disabled by default and removed from the active failover chain).
- *Verified model IDs and measured dev metrics are recorded in [docs/experiments.md](docs/experiments.md).*
