# MemoryMesh — Conflict-Aware Long-Term AI Memory

MemoryMesh is a conflict-aware memory engine for AI agents. Instead of blindly appending statements, it compares incoming claims against stored memories and classifies each into **REPLACE**, **MODIFY**, **COEXIST**, or **REJECT**, while tracking temporal validity intervals, source provenance, confidence, contexts, and dependencies.

> **Status**: Day 1 Step 1B core data model & SQLite store. See [AGENTS.md](AGENTS.md), [docs/problem-framing.md](docs/problem-framing.md), [docs/architecture.md](docs/architecture.md), and reference materials in [docs/reference/MemoryMesh_Idea_and_Rules.txt](docs/reference/MemoryMesh_Idea_and_Rules.txt), [docs/reference/How_to_Use_20_Layer_Playbook_in_Antigravity.txt](docs/reference/How_to_Use_20_Layer_Playbook_in_Antigravity.txt), and [docs/reference/AI-ML-Production-Playbook_H.pdf](docs/reference/AI-ML-Production-Playbook_H.pdf).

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

## Quality Checks

```powershell
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest
```

## Third-Party Technologies, SDKs, Providers & Disclosures

*(Updated continuously as verified during implementation.)*

### Python Libraries & Tooling
- **FastAPI** & **Uvicorn** — HTTP API serving and ASGI runtime
- **Pydantic** & **pydantic-settings** — Schema validation and environment configuration
- **google-genai** — Official Google Gemini Python SDK
- **httpx** — HTTP client for OpenAI-compatible provider endpoints and tests
- **SQLite (`sqlite3` stdlib + FTS5)** — Embedded transactional storage and full-text candidate search
- **pytest**, **ruff**, **mypy** — Testing, linting/formatting, and static type checking

### External LLM API Providers (Configured via `.env`, One Key per Provider)
- **Google Gemini API** (`google-genai`)
- **Groq**, **Cerebras**, **NVIDIA NIM**, **OpenRouter**, **Mistral AI**, **Hugging Face Router** (via generic OpenAI-compatible HTTP client)
- **GitHub Models** — *Retired* (`retired July 30, 2026, catalog returns a static OK stub`; disabled by default and removed from the active failover chain).
- *Verified model IDs and measured provider metrics will be recorded in `docs/decisions/` and `docs/experiments.md` once evaluated.*
