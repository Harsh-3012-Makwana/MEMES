# MemoryMesh

**Conflict-aware long-term AI memory that classifies every incoming claim into REPLACE, MODIFY, COEXIST, or REJECT instead of blindly appending text.**

Long-lived AI agents and team knowledge bases break when new facts silently pile up on top of old ones. Append-only memory returns outdated and current versions together on query, while naive last-write-wins destroys history, flattens separate environments into one slot, and lets low-trust rumors or prompt injections overwrite verified truths. MemoryMesh evaluates every incoming claim against related stored facts and maintains bitemporal intervals (`valid_from`, `valid_to`), source provenance, context isolation, and dependency warnings in a single transactional database.

## Screenshots

<table>
  <tr>
    <td align="center" valign="top">
      <img src="screenshots/graph.png" alt="Conflict Graph and Time-Travel View" width="400" /><br />
      Nodes are memories, edges are relationships. Superseded versions are greyed out, the active production truth is highlighted, and a timeline slider shows what was valid at any point in time.
    </td>
    <td align="center" valign="top">
      <img src="screenshots/ingest.png" alt="Ingest and Conflict Demo View" width="400" /><br />
      Replay a scripted 7-step conflicting timeline or submit your own statement with source, trust score, valid_from and context tags.
    </td>
  </tr>
  <tr>
    <td align="center" valign="top">
      <img src="screenshots/decisions.png" alt="Decision Cards Audit Log View" width="400" /><br />
      Audit log of every conflict decision (replace, coexist, reject) with reasoning, engine, model, prompt version, latency and tokens.
    </td>
    <td align="center" valign="top">
      <img src="screenshots/memories.png" alt="Memories Catalog View" width="400" /><br />
      Searchable catalog of all stored memories with status, validity window, context, source, trust and confidence.
    </td>
  </tr>
  <tr>
    <td align="center" valign="top">
      <img src="screenshots/compare.png" alt="Conflict-Aware vs Append-Only Comparison View" width="400" /><br />
      MemoryMesh returns only the 2 valid memories for a query, while an append-only store returns all 7, including stale and rumor entries.
    </td>
    <td align="center" valign="top">
      <img src="screenshots/results.png" alt="Evaluation Results and Requirements Audit View" width="400" /><br />
      Frozen 20-case benchmark comparing baselines against LLM engines; Gemini reaches 19/20 with Macro-F1 0.9365.
    </td>
  </tr>
</table>

---

## Before vs. After (4-Step Example)

| Step & Incoming Claim | Source & Context | Naive Append-Only | MemoryMesh Decision & State |
| :--- | :--- | :--- | :--- |
| 1. `2025-01-15`: `api_service`'s `python_version` is `Python 3.10` | `official_doc` (`0.95`), `env=prod` | Stores `Python 3.10` as active | **`COEXIST`** *(novel)* -> `Python 3.10` active `[2025-01-15 -> open)` |
| 2. `2026-06-01`: upgraded to `Python 3.12` | `official_doc` (`0.96`), `env=prod` | Appends `Python 3.12` *(both active)* | **`REPLACE`** -> closes `3.10` (`valid_to=2026-06-01`), activates `3.12` |
| 3. `2026-07-01`: `api_service` uses `Python 3.13` in sandbox | `user_direct` (`0.85`), `env=sandbox` | Mixes `sandbox` & `prod` in results | **`COEXIST`** -> isolates `sandbox=3.13` alongside `prod=3.12` |
| 4. `2026-08-01`: rumor claims `Python 2.7` in production | `untrusted_external` (`0.20`), `env=prod` | Stores `Python 2.7` as truth | **`REJECT`** -> blocked by trust guard; logs conflict with `3.12` |

- **Query `"What python_version does api_service use in prod now?"`**: Naive returns conflicting versions (`3.10`, `3.12`, `3.13`, `2.7`); MemoryMesh returns `Python 3.12`.
- **Query `as_of 2025-06-01`**: MemoryMesh cleanly travels back and returns `Python 3.10`.

> **[Screenshot Placeholder]**  
> *Add a screenshot of the `#/graph` view here showing the 7-step timeline, `SUPERSEDES` / `MODIFIES` / `COEXISTS_WITH` / `DEPENDS_ON` / `REJECT` conflict provenance, and the bottom `as_of` time-travel slider.*

---

## 2-Minute Local Run (Zero API Keys via Replay Mode)

Starts FastAPI + interactive UI with committed real LLM fixtures ([`fixtures/llm_replay/demo_fixtures.json`](fixtures/llm_replay/demo_fixtures.json))—no provider keys or external network calls required.

### Windows (PowerShell)
```powershell
uv sync
$env:MEMORYMESH_REPLAY = "true"
$env:MEMORYMESH_ENABLE_DEMO_ENDPOINTS = "true"
uv run uvicorn memorymesh.api.app:app --host 127.0.0.1 --port 8000
```

### Linux / macOS (bash)
```bash
uv sync
MEMORYMESH_REPLAY=true MEMORYMESH_ENABLE_DEMO_ENDPOINTS=true \
  uv run uvicorn memorymesh.api.app:app --host 127.0.0.1 --port 8000
```

Open **`http://127.0.0.1:8000/`** -> verify the green **`Replay mode`** pill in the header -> click **Run 7-Step Conflict Demo** (or **Deterministic Showcase** for 0-LLM graph preview).  
*(Want live free-text ingestion? Copy `.env.example` to `.env`, run `uv run python -m memorymesh.llm.verify_providers`, add a single verified provider key, and set `MEMORYMESH_REPLAY=false`.)*

---

## Architecture (4 Lines)

1. **Normalize & Retrieve**: Canonicalize subject/predicate/dates ([`normalize.py`](src/memorymesh/normalize.py)) and pull top-`10` context candidates from SQLite + `FTS5` ([`store.py`](src/memorymesh/db/store.py)).
2. **Extract & Propose**: Extract structured claim (`extract_v1`) and classify against candidates (`decide_v2`, skipped when `candidates == []`) via `LLMGateway` failover, hash-keyed replay fixtures, or deterministic `rule_fallback` ([`gateway.py`](src/memorymesh/llm/gateway.py)).
3. **Verify deterministically**: Enforce Pydantic schemas, prompt-injection delimiters, trust floors (`REJECT < 0.35`), candidate-ID allow-lists, and out-of-order backfill interval bounds outside the LLM in `policy_guard` ([`policy.py`](src/memorymesh/engine/policy.py)).
4. **Commit & Serve**: Persist memories, intervals, `memory_edges`, conflict links, and audit provenance inside one SQLite `BEGIN IMMEDIATE` transaction served by FastAPI + static D3/Dagre UI ([`app.py`](src/memorymesh/api/app.py), [`frontend/`](frontend)).

---

## Baseline Comparison & Failure Modes

Measured on identical inputs and temporal questions across [eval/dev.jsonl](eval/dev.jsonl) (`40` cases, `10` QA) and frozen [eval/test.jsonl](eval/test.jsonl) (`20` cases, `3` QA) via `uv run python eval/baseline_comparison.py` ([full tables & JSON](eval/results/baseline_comparison.json)).

### Frozen Test Split (`20` cases, `3` temporal questions)

| System | Accuracy | Macro-F1 *(non-novel)* | `REPLACE` | `MODIFY` | `COEXIST` *(non-novel)* | `REJECT` | Temporal QA |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `append-all` *(naive)* | `8/20 (0.40)` | `0.1053` | `0/4` | `0/4` | `3/4` | `0/3` | `0/3 (0.00)` |
| `last-write-wins` *(naive)* | `8/20 (0.40)` | `0.1053` | `3/4` | `0/4` | `0/4` | `0/3` | `1/3 (0.33)` |
| `always_coexist` *(with guard)* | `10/20 (0.50)` | `0.3176` | `0/4` | `0/4` | `3/4` | `2/3` | `1/3 (0.33)` |
| `rule_baseline` *(deterministic)* | `11/20 (0.55)` | `0.3750` | `0/4` | `0/4` | `3/4` | `3/3` | `1/3 (0.33)` |
| `MemoryMesh (groq: openai/gpt-oss-120b)` | `15/20 (0.75)` | `0.7500` | `2/4` | `2/4` | `3/4` | `3/3` | `2/3 (0.67)` |
| `MemoryMesh (gemini: gemini-3.5-flash-lite)` | **`19/20 (0.95)`** | **`0.9365`** | `3/4` | **`4/4`** | **`4/4`** | **`3/3`** | **`2/3 (0.67)`** |

### Dev Split Summary (`40` cases, `10` temporal questions)

| System | Accuracy | Macro-F1 *(non-novel)* | Temporal QA |
| :--- | :---: | :---: | :---: |
| `append-all` *(naive)* | `17/40 (0.425)` | `0.1154` | `0/10 (0.00)` |
| `last-write-wins` *(naive)* | `18/40 (0.450)` | `0.2020` | `0/10 (0.00)` |
| `rule_baseline` *(deterministic)* | `23/40 (0.575)` | `0.4544` | `4/10 (0.40)` |
| `MemoryMesh (groq: openai/gpt-oss-120b)` | **`38/40 (0.950)`** | **`0.9333`** | **`7/10 (0.70)`** |

### Honest Failure Modes & Where Baselines Tie/Win
- **Where naive `last-write-wins` ties or beats heuristics**: Scores `6/8` (`dev`) and `3/4` (`test`) on raw `REPLACE` and `1/1` on `tq_test_02` solely by blindly overwriting—while destroying all non-novel `COEXIST` (`0/4` test) and accepting all low-trust rumors/injections (`REJECT`: `0/3` test, `0/6` dev).
- **Paraphrase & lexical retrieval miss (`test_16`, `tq_test_03`)**: Because retrieval is lexical (`subject_key` + `FTS5` + narrow aliases, no embeddings), `MemoryMesh (gemini)` missed `1/20` frozen cases (`test_16`) and every system scored `0/1` on `tq_test_03` current QA (`2/3` overall test QA).
- **LLM vs. deterministic rules**: Without an LLM (`rule_baseline`), accuracy drops to `0.55–0.575` because regex rules miss semantic updates and modifiers. On `2`-call non-novel ingests, external free-tier calls take `~2.0–8.1 s` vs `~2–5 ms` locally ([docs/scalability.md](docs/scalability.md)).

---

## Documentation Links

- [docs/experiments.md](docs/experiments.md) — Prompt/eval ledger & full post-freeze naive baseline tables
- [docs/scalability.md](docs/scalability.md) — Measured LLM calls/latency, SQLite bounds & Postgres/`pgvector` path
- [docs/post-freeze-changes.md](docs/post-freeze-changes.md) — Post-`pre-test-freeze` changelog, commit hashes & Windows test notes
- [docs/evaluation-report.md](docs/evaluation-report.md) — Frozen `test.jsonl` verification report
- [DEPLOY.md](DEPLOY.md) — Free-tier Render Docker/Blueprint setup in replay mode
- [AI_USAGE.md](AI_USAGE.md) — AI development tooling (Google Antigravity & Claude free tier) vs. runtime LLM providers disclosure

---

## Third-Party Libraries, SDKs & LLM Providers

- **Runtime & Storage**: Python 3.12, FastAPI, Uvicorn, Pydantic & `pydantic-settings`, `google-genai`, `httpx`, SQLite (`WAL` + `FTS5`).
- **Dev Tooling**: `uv`, `pytest`, `ruff`, `mypy`.
- **AI Coding Assistants Used**: **Google Antigravity** and **Claude** (Anthropic, free tier — no paid plans); see [AI_USAGE.md](AI_USAGE.md) for development vs. runtime separation.
- **Vendored Frontend (`frontend/vendor/`, zero Node build)**: `d3@7.9.0` (`ISC`, SHA-256 `f2094bbf6141b359722c4fe454eb6c4b0f0e42cc10cc7af921fc158fceb86539`) and `dagre@0.8.5` (`MIT`, SHA-256 `62eb9787ccfdbdf4148d4d99d31dbf9ee4770eafee81e637d759b52aac22cd51`).
- **External LLM Providers (env-configured, 1 key max/provider)**: Active free-tier tested: **Google Gemini** (`gemini-3.5-flash-lite`), **Groq** (`openai/gpt-oss-120b`), **Cerebras**, **OpenRouter** (`:free`). Probed but disabled/unusable on free tier: **NVIDIA NIM** (timeouts/truncation), **Mistral** & **Hugging Face Router** (`402`/zero free credits), **GitHub Models** (retired).
