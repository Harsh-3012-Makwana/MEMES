# System Architecture — MemoryMesh

> Grounded in **Layer 2 (System Design)**, **Layer 6 (Evaluation)**, **Layer 7 (LLM & RAG)**, and **Layer 14 (Security)** of [AI-ML-Production-Playbook_H.pdf](file:///c:/Users/Harsh/Documents/SNH/MemoryMesh%20Conflict-Aware%20Long-Term%20AI%20Memory/docs/reference/AI-ML-Production-Playbook_H.pdf) and [problem-framing.md](file:///c:/Users/Harsh/Documents/SNH/MemoryMesh%20Conflict-Aware%20Long-Term%20AI%20Memory/docs/problem-framing.md).  
> **Verification & Honesty Rule**: No model IDs, SDK versions, or provider rate limits are assumed from memory. All models, versions, and free-tier quotas must be verified from live provider model-list responses and official docs before configuration. Unmeasured latency/cost targets are labeled `ESTIMATE`.

---

## 1. Architecture Overview & Serving Mode

MemoryMesh uses a **single-process FastAPI modular monolith** backed by an embedded **SQLite** database (`WAL` mode + `FTS5`), with multi-provider LLM calls isolated behind one **`LLMGateway`**.

- **Serving Mode Choice**: **Online synchronous request/response (`uvicorn`)** rather than batch jobs, queues, or microservices.
  - *Why*: Conflict resolution requires immediate transactional feedback (*"was this claim accepted, superseded, modified, or rejected, and why?"*) for interactive agents and the live hackathon demo. Splitting storage and extraction across separate processes adds split-brain failure modes with zero benefit in a 5-day solo build.
  - *Isolation within the monolith*: Every LLM call goes through `LLMGateway` with per-provider timeouts, retry-once on schema failure, cooldown-based failover across configured free-tier providers, and deterministic `rule_fallback` as the guaranteed final step.

---

## 2. Component Diagram

```mermaid
flowchart TB
    User["User / AI Agent / Web UI"] --> API["FastAPI Layer (Pydantic Validation, Limits, /ingest, /query, /timeline, /compare/naive)"]
    API --> Guard["Pre-LLM Policy & Injection Guard"]
    Guard -->|"Untrusted / Empty / Policy Fail"| RejectLog["Decision Logger -> REJECT"]

    API -->|"Mirror Raw Text for Side-by-Side Demo"| NaiveStore[("naive_memories Table (Append-Only Baseline Demo)")]

    Guard -->|"Pass Policy Gate"| Extractor["Claim Extractor (Shared Normalization Module)"]
    Extractor --> Gateway["LLMGateway (Provider Registry + Priority Failover + Cooldowns)"]
    Gateway -->|"Gemini Adapter (google-genai)"| Gemini["Gemini API"]
    Gateway -->|"Generic OpenAI-Compat Client (httpx)"| OpenAICompat["Free-Tier Providers: Groq, Cerebras, NIM, OpenRouter, Mistral, HF/GitHub"]
    Gateway -->|"All Providers Failed / Cooldown / Rule Mode"| RuleEngine["Deterministic Rule Extractor & Decider (rule_baseline / rule_fallback)"]

    Extractor --> CandidateSearch["Candidate Retriever (Namespace + Subject/Predicate Key + SQLite FTS5)"]
    CandidateSearch --> Store[("SQLite DB: memories, memory_edges, sources, decision_events, memory_fts")]
    CandidateSearch -->|"Top-K Related Memories (XML Data-Delimited)"| ConflictEngine["Conflict Decision Engine"]

    ConflictEngine --> Gateway
    ConflictEngine --> RuleEngine

    ConflictEngine --> Resolver["Deterministic Policy, Out-of-Order Temporal & Graph Resolver"]
    Resolver -->|"Single ACID Transaction"| Store
    RejectLog --> Store

    User -->|"Query / Time-Travel Slider (as_of, mode, context)"| Retriever["Temporal & Context Retrieval Engine"]
    Retriever --> Store
    Retriever -->|"Active + Historical + Provenance + Contradictions + Dependencies"| User

    EvalHarness["Eval Harness (/eval: ~40 dev vs ~20 frozen test, is_novel slice)"] --> Extractor
    EvalHarness --> ConflictEngine
    EvalHarness --> Retriever
```

---

## 3. Data Model (SQLite Relational + Graph + Provenance)

Everything lives in one ACID SQLite database (`PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;`). No separate graph or vector database is used, preventing cross-store drift during atomic `REPLACE` and `MODIFY` state transitions.

```mermaid
erDiagram
    SOURCES ||--o{ MEMORIES : provides
    SOURCES ||--o{ DECISION_EVENTS : originates
    MEMORIES ||--o{ MEMORY_EDGES : from_memory
    MEMORIES ||--o{ MEMORY_EDGES : to_memory
    DECISION_EVENTS ||--o{ MEMORY_EDGES : creates

    SOURCES {
        text id PK
        text name
        text source_type
        real trust_score
        text metadata_json
        text created_at
    }

    MEMORIES {
        text id PK
        text namespace
        text raw_text
        text normalized_claim
        text subject_key
        text predicate_key
        text object_value
        text context_tags_json
        text valid_from
        text valid_to
        text date_precision
        text ingested_at
        text status
        real confidence
        text source_id FK
        text root_memory_id
        text extraction_engine
        text extraction_provider
        text model_version
        text prompt_version
        text created_at
        text updated_at
    }

    MEMORY_EDGES {
        text id PK
        text namespace
        text from_memory_id FK
        text to_memory_id FK
        text relation_type
        text reason
        real confidence
        text decision_event_id FK
        text created_at
    }

    DECISION_EVENTS {
        text id PK
        text namespace
        text input_text
        text source_id FK
        text candidate_ids_json
        text is_novel
        text decision
        text resulting_memory_id
        text reason
        text decision_engine
        text provider
        text model_version
        text prompt_version
        integer latency_ms
        text token_usage_json
        text validation_status
        text created_at
    }

    NAIVE_MEMORIES {
        text id PK
        text namespace
        text raw_text
        text source_id
        text ingested_at
    }
```

### Key Modeling Mechanics
1. **Bitemporal Validity & Out-of-Order Integrity (`valid_from`, `valid_to`, `date_precision`, `ingested_at`)**:
   - Stored as normalized UTC ISO-8601 strings using half-open intervals `[valid_from, valid_to)`, with `date_precision` (`"exact"`, `"approximate"`, `"inferred_ingest"`, `"missing"`).
   - `valid_to IS NULL` marks the claim as **currently valid** (`status = "active"`).
   - When `REPLACE` or `MODIFY` triggers chronologically forward, the prior memory stays in history (`status = "superseded"` or `"modified"`, `valid_to` closed deterministically).
   - **Out-of-Order Temporal Rule**: If an incoming claim arrives with a `valid_from` **older** than the current active memory on the same `(subject_key, predicate_key, context)`, it **MUST NOT supersede** the newer active memory. Instead, the deterministic resolver inserts it as a closed historical record (`status = "superseded"`, `valid_to = newer_active.valid_from`) and writes `newer_active -> SUPERSEDES -> older_historical` so `as_of` time-travel queries recover both intervals accurately.
2. **Source Provenance & Full Provider Logging (`sources` + `decision_events`)**:
   - Every source has `source_type` and `trust_score` (`0.0–1.0`).
   - Every ingestion attempt—including `REJECT`—writes an immutable `decision_events` row logging `provider`, `model_version`, `decision_engine`, `prompt_version`, `candidate_ids_json`, `is_novel`, `latency_ms`, and `validation_status`.
3. **Confidence (`0.0–1.0`)**:
   - Deterministic scoring in `normalize.py` combining `source.trust_score`, extractor certainty, and corroboration/contradiction adjustments. (Post-core stretch: if optional consensus mode is enabled across 2–3 providers, disagreement reduces confidence.)
4. **Relationships & Dependencies (`memory_edges`)**:
   - Allowed `relation_type` values: `SUPERSEDES`, `MODIFIES`, `COEXISTS_WITH`, `CONTRADICTS`, `DEPENDS_ON`, `SUPPORTS`.
   - On `REPLACE` or `MODIFY`, outbound/inbound `DEPENDS_ON` edges are traversed to return `impacted_dependents` so downstream facts relying on a changed assumption are flagged immediately.
5. **Naive Append-Only Comparison Store (`naive_memories`)**:
   - Lightweight append-only table inside the same SQLite DB storing raw statements without conflict detection or trust filtering, backing the side-by-side `/compare/naive` demo endpoint.
6. **Search Index (`memory_fts`)**:
   - SQLite `FTS5` virtual table synced in the same transaction. **No embedding table/vector store is built unless `candidate recall@5 < 0.90` is measured on `eval/dev.jsonl`.**

---

## 4. Multi-Provider LLMGateway & End-to-End Flow

### 4.1 Provider Registry & Failover Chain
All external LLM calls flow through `src/memorymesh/llm/gateway.py` using a config-driven registry (no hard-coded model names or keys; one key per provider only):

- **Registry Schema (`ProviderConfig`)**:
  - `name` (e.g., `gemini`, `groq`, `cerebras`, `nvidia_nim`, `openrouter`, `mistral`, `huggingface` / `github_models`)
  - `provider_type` (`"gemini"` or `"openai_compatible"`)
  - `base_url` (for OpenAI-compatible endpoints)
  - `model` (populated strictly from Day 1 live model-list verification + `.env`)
  - `api_key_env_var` (name of env var holding that provider's single key)
  - `priority` (integer sort order for failover)
  - `enabled` (boolean flag; providers missing an API key are automatically skipped)
- **Adapters**:
  - **Gemini adapter**: Uses `google-genai` SDK (resolved by `uv`).
  - **Generic OpenAI-compatible client**: Uses approved `httpx` calling standard `/chat/completions` JSON endpoints across Groq, Cerebras, NVIDIA NIM, OpenRouter (`:free`), Mistral, and Hugging Face / GitHub Models (ask user before adding `openai` if needed later).
- **Failover, Cooldown & Uniform Trust**:
  1. Select enabled providers with configured keys sorted by `priority` (or explicit `--provider` during eval).
  2. Skip providers currently inside a cooldown window (triggered by HTTP `429`, request timeout, `5xx`, or failed JSON validation after 1 schema-error retry).
  3. **Uniform trust**: Every provider's output is treated as equally untrusted, validated through the exact same Pydantic schema (`ExtractedClaim` / `ConflictDecisionProposal`), and enforced by the exact same Python policy resolver.
  4. If every enabled provider fails or is cooling down, execute **`rule_fallback`** so ingestion degrades cleanly without crashing.
  5. *Optional post-core stretch*: **Consensus mode** (only after core API + UI + tests pass) queries 2–3 configured providers and lowers confidence on disagreement.

### 4.2 End-to-End Ingestion, Comparison & Retrieval Flow

```mermaid
sequenceDiagram
    participant C as Client / Demo UI
    participant A as FastAPI + Policy Guard
    participant E as Claim Extractor (Gateway / Rules)
    participant S as SQLite Store + FTS5
    participant D as Conflict Engine + Temporal Resolver

    C->>A: POST /ingest (text, source, trust, valid_from, context, namespace)
    A->>A: Validate payload & mirror to naive_memories (for demo comparator)
    alt Trust < Floor OR Injection/Empty Policy Fail
        A->>S: Log REJECT to decision_events (provider=none, engine=policy_guard)
        A-->>C: 200 OK (decision=REJECT, reason)
    else Passes Pre-Guard
        A->>E: Extract structured claim (XML-delimited untrusted text)
        E-->>A: ExtractedClaim + extraction provider/model
        A->>S: Retrieve Top-K candidates (namespace + subject_key + FTS5)
        S-->>A: Candidate memories (K <= 10)
        A->>D: Classify vs candidates (LLMGateway failover chain -> rule_fallback)
        D->>D: Validate IDs + enforce trust floor + out-of-order valid_from check
        D->>S: BEGIN IMMEDIATE -> Update intervals + Insert memory + Edges + Event -> COMMIT
        S-->>D: Committed state + impacted_dependents
        D-->>C: 200 OK (decision, is_novel, provider, model, impacted_dependents)
    end
```

### 4.3 Demo & Query API Endpoints
- `POST /ingest`: Runs full MemoryMesh pipeline (and optionally mirrors raw input to `naive_memories` when demo mode is active).
- `POST /query`: Temporal (`current`, `historical`, `as_of`, `all`) and context-scoped retrieval with provenance, contradiction warnings, and dependency context.
- `GET /timeline`: Supports **`as_of` date query parameter** (`GET /timeline?namespace=...&as_of=2025-06-01T00:00:00Z`) returning the exact state snapshot at that timestamp plus timeline events for a time-travel slider.
- `POST /compare/naive` (and/or `GET /compare/naive`): Side-by-side comparison returning what a **naive append-only memory store** returns for a query vs what **MemoryMesh** returns (showing eliminated stale facts, isolated contexts, and rejected rumors).
- `GET /memories`, `GET /graph`, `GET /decisions`, `GET /health`: Inspection endpoints for graph nodes/edges, decision audit trail (with provider/model), and health readiness.

---

## 5. Stack Choices, Challenges & Rejected Alternatives

| Component | Chosen Stack | Rejected Alternative | Justification |
| :--- | :--- | :--- | :--- |
| **API & Validation** | Python `3.12` (`uv`) + FastAPI + Pydantic + `pydantic-settings` | Node.js / Flask / Django | Pydantic-native contracts; Python `3.12` avoids WindowsApps `python.exe` errors; `uv` handles reproducible dependency resolution. |
| **Database & Search** | Single SQLite (`WAL` + `FTS5`) | Neo4j / Postgres / Qdrant / Chroma | Atomic ACID transitions across memories, intervals, edges, and audit logs in one file. Embeddings skipped unless measured `recall@5 < 0.90`. |
| **LLM Gateway** | `google-genai` + generic `httpx` OpenAI-compatible client over 5–7 free-tier providers | Single hard-coded LLM provider or adding heavy orchestration frameworks | Protects live demo and eval runs from single-provider rate limits (`429`) and outages; zero unapproved dependencies (`openai` omitted unless needed and approved). |
| **Decision Engine** | Hybrid: Multi-provider LLM + uniform deterministic policy & out-of-order temporal resolver + `rule_fallback` | Pure-LLM end-to-end decisioning | Deterministic Python enforces trust floors, candidate-ID allow-lists, and out-of-order interval safety regardless of which provider responded. |
| **Web Frontend** | Zero-build static HTML/CSS/Vanilla JS served by FastAPI | React / Next.js / Vite | `node` is not installed locally; static UI eliminates dual-server/CORS setup. **UI design check-in happens at end of Day 2 before building skeleton on Day 3.** |

---

## 6. Planned Repository Structure

```text
memorymesh/
├── .gitignore                       # Ignores .env, .venv, *.db, caches (git init active)
├── .python-version                  # Pinned 3.12
├── .env.example                     # Documented provider keys, base URLs, models, thresholds
├── AGENTS.md                        # Project rules, commands, decisions
├── pyproject.toml                   # Approved dependencies only (uv-resolved)
├── README.md                        # Setup + full third-party provider/model/SDK/library disclosures
├── docs/
│   ├── problem-framing.md           # Problem, metrics, error-cost matrix, baseline, non-goals
│   ├── architecture.md              # Architecture, schema, multi-provider gateway, risks
│   ├── reference/                   # Project brief, playbook guide, and 20-layer playbook PDF
│   ├── decisions/                   # ADRs (including Day 1 live model verification record)
│   ├── experiments.md               # Measured rule_baseline vs per-provider eval tables
│   ├── evaluation-report.md         # Final frozen test & slice report
│   └── demo-script.md               # Day 5 hackathon demo video & walkthrough script
├── prompts/
│   ├── extract_v1.md                # Versioned claim extraction template
│   └── decide_v1.md                 # Versioned conflict classification template
├── eval/
│   ├── dev.jsonl                    # ~40 hand-verified cases (dev iteration)
│   ├── test.jsonl                   # ~20 hand-verified frozen cases (checksummed)
│   └── temporal_queries.jsonl       # Timeline, as_of, out-of-order, missing-date & context queries
├── src/memorymesh/
│   ├── config.py                    # Settings + ProviderConfig registry from env/config
│   ├── schemas.py                   # Pydantic models (ExtractedClaim, ConflictDecision, API DTOs)
│   ├── normalize.py                 # Single shared subject/predicate/date/confidence module
│   ├── db/
│   │   ├── schema.sql               # SQLite tables (incl. naive_memories) + FTS5 + indexes
│   │   └── store.py                 # Transactional repository + FTS5 candidate lookup
│   ├── llm/
│   │   ├── prompts.py               # Versioned prompt loader + variable checks
│   │   ├── verify_providers.py      # Day 1 script: list live models per enabled key
│   │   ├── gemini_adapter.py        # google-genai adapter
│   │   ├── openai_compat.py         # Generic httpx OpenAI-compatible adapter
│   │   └── gateway.py               # Priority failover, per-provider cooldown, retry, rule fallback
│   ├── engine/
│   │   ├── rules.py                 # Deterministic rule_baseline / rule_fallback
│   │   ├── policy.py                # Pre-LLM guard + post-LLM ID/trust/out-of-order resolver
│   │   ├── pipeline.py              # End-to-end ingestion + naive demo mirroring
│   │   └── retrieval.py             # Temporal (current/historical/as_of) & naive comparison
│   ├── eval/
│   │   └── run.py                   # Eval harness (is_novel split, per-provider vs rule_baseline)
│   └── api/
│       └── app.py                   # FastAPI routes + static frontend mount
├── frontend/                        # Skeleton built Day 3 ONLY after end-of-Day-2 UI check-in
│   ├── index.html
│   ├── styles.css
│   └── app.js
└── tests/
    ├── unit/                        # Normalization, out-of-order intervals, missing dates, policy
    ├── integration/                 # SQLite ACID transitions, failover/cooldown, API endpoints
    └── security/                    # Prompt injection, XSS escaping, size limits, namespace isolation
```

---

## 7. Third-Party Providers, Free-Tier Cost & Disclosures

- **Candidate Providers**: Gemini (`google-genai`), plus free-tier OpenAI-compatible APIs via `httpx` (Groq, Cerebras, NVIDIA NIM, OpenRouter `:free`, Mistral, Hugging Face router / GitHub Models).
- **Operational Rules**:
  - Verify live available models and official free-tier RPM/RPD/TPM limits before enabling any provider in `.env`.
  - **One key per provider only** (never multiple keys/accounts per provider).
  - Route bulk `eval/dev.jsonl` sweeps to high-quota verified providers; preserve low-quota providers for interactive demo failover or spot checks.
  - Expected hackathon API spend: `$0` on verified free tiers (`ESTIMATE` — subject to verified provider quotas).
- **Mandatory Disclosure**: `README.md` will explicitly list every provider, verified model ID, SDK, and open-source Python library used.

---

## 8. The 3 Riskiest Decisions

| Rank | Risky Decision | How It Could Fail | Mitigation & Early Verification |
| :--- | :--- | :--- | :--- |
| **1** | **Skipping embeddings initially (FTS5 + normalized keys only)** | Synonyms or paraphrases (*"Server A"* vs *"prod-web-1"*, *"Python runtime"* vs *"language version"*) miss candidate retrieval, turning a `REPLACE` into a silent false `COEXIST` (`is_novel` misclassified). | Shared alias/token normalization + OR-expanded FTS5 queries. Measure **candidate recall@5** on `eval/dev.jsonl` on Day 2; add embeddings **only if measured recall@5 < 0.90**. |
| **2** | **Handling out-of-order, missing, and ambiguous dates alongside `REPLACE`/`MODIFY`/`COEXIST` boundaries** | Older backfill facts overwrite newer active state, undated facts falsely supersede dated ones, or refinements wipe parent facts. | Deterministic Python temporal resolver enforces out-of-order safety (`older valid_from` never supersedes newer active memory) and explicit `date_precision`; dedicated unit + eval cases for out-of-order and missing/ambiguous dates. |
| **3** | **Multi-provider structured output drift & indirect prompt injection** | Different free-tier models vary in JSON instruction following or get hijacked by malicious text stored in prior memories. | Enforce strict uniform Pydantic validation (retry once, then cooldown/failover, then `rule_fallback`), wrap all user/memory text in XML data tags, enforce trust floors and ID allow-lists outside all LLMs, and verify with `tests/security/`. |
