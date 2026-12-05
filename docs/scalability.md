# MemoryMesh Scalability & Feasibility

## 1. Current Storage & Concurrency (`SQLite + WAL + FTS5`)
MemoryMesh stores `sources`, `memories`, `memory_edges`, `decision_events`, and `memory_fts` inside a single SQLite database ([store.py](../src/memorymesh/db/store.py)) configured with `WAL` mode and `foreign_keys=ON`. Every ingestion runs inside a `threading.RLock()` (`_synchronized`) and `BEGIN IMMEDIATE` transaction so interval closure, graph edges, FTS index updates, and audit events commit atomically with zero cross-store drift. This keeps single-host local overhead tiny (~`2–5 ms` writes, `< 1 ms` queries), but serializes all writes onto one process and one disk file.

## 2. Namespace Isolation & Multi-Tenancy
All tables and composite indexes (`idx_memories_ns_status`, `idx_memories_ns_subject_predicate`, `idx_memories_ns_validity`) scope reads/writes by a `namespace` string, and `/demo/*` routes restrict mutations to `demo*`. **Current limit**: `namespace` is logical partitioning only—there is no user authentication, RBAC, tenant-level rate limit, or encryption-at-rest isolation.

## 3. LLM Calls & Latency Per Ingest (Measured)
Measured via [eval/measure_ingest_latency.py](../eval/measure_ingest_latency.py) -> [eval/results/ingest_latency_measurement.json](../eval/results/ingest_latency_measurement.json) (temporary SQLite DB, 4 sequential claims covering all call paths):

| Path / Provider | Calls / Ingest | Measured Wall Latency (ms) | Notes |
| :--- | :---: | :--- | :--- |
| `rule_baseline` + `policy_guard` | `0` | `p50=1.99`, `p95=5.05` *(query `p50=0.09`, `p95=0.37`)* | Pure local SQLite + regex rules (`0` network). |
| Pre-ingest `REJECT` (`trust < 0.35` / injection) | `0` | `3.26` *(Gemini env)* – `3.44` *(Groq env)* | Blocked before LLM extraction. |
| Net-new claim (`candidates == []`, `groq` / `gemini`) | `1` | `1289.66` (`groq`) / `4367.01` (`gemini`) | `no_candidate_fastpath` skips `decide_v2`. |
| Candidate-bearing claim (`extract_v1` + `decide_v2`) | `2` *(+retries on fail)* | `2006.95` (`groq`, step 2) / `7978.40–8080.64` (`gemini`) | Groq step 3 hit `429` (`rule_fallback` in `1339.64 ms`). |

*(External HTTP calls account for `> 99%` of end-to-end ingest latency; free-tier RPM/TPM limits require request spacing and trigger failover/cooldown under concurrency.)*

## 4. Path to Postgres & Hybrid Retrieval
Because storage sits behind `MemoryStore`, migrating to multi-worker serving requires swapping SQLite for pooled **Postgres** (same relational + temporal tables + row-level security keyed on authenticated `tenant_id`) and migrating synchronous LLM calls to background task workers when agents do not need blocking conflict confirmation. For retrieval, replace `memory_fts` + `_PREDICATE_ALIASES` with Postgres `tsvector` + `pgvector` hybrid search (fused via Reciprocal Rank Fusion) to recover semantically paraphrased candidates like `test_16` without losing exact ID/date filtering.

## 5. Known Bottlenecks
- **Single-writer lock**: `MemoryStore._lock` + `BEGIN IMMEDIATE` blocks concurrent writers beyond single-node throughput.
- **Synchronous `2`-call LLM hop**: Non-novel ingests block for `~2–8 s` on external free-tier APIs and serialize per provider (`_provider_locks`).
- **Lexical-only top-`10` candidate cap**: `MEMORYMESH_MAX_CANDIDATES=10` misses synonyms/paraphrases outside `subject_key`, FTS5 keywords, and `_PREDICATE_ALIASES`.
- **In-Python post-filters**: `context_relation` and `is_valid_at` filter in Python after fetching candidates; `search_naive_memories` scans all `naive_memories` in the namespace.
