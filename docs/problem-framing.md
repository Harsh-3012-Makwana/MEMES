# Problem Framing & Success Metrics — MemoryMesh

> Grounded in **Layer 1 (Problem Framing)** and **Layer 6 (Evaluation)** of [AI-ML-Production-Playbook_H.pdf](file:///c:/Users/Harsh/Documents/SNH/MemoryMesh%20Conflict-Aware%20Long-Term%20AI%20Memory/docs/reference/AI-ML-Production-Playbook_H.pdf) and the requirements in [MemoryMesh_Idea_and_Rules.txt](file:///c:/Users/Harsh/Documents/SNH/MemoryMesh%20Conflict-Aware%20Long-Term%20AI%20Memory/docs/reference/MemoryMesh_Idea_and_Rules.txt).  
> **Honesty rule**: No code or benchmarks have been run yet. Every target or projected metric below is explicitly labeled `ESTIMATE`.

---

## 1. Problem Statement & Core Decision

Standard AI memory systems (append-only logs or vector RAG) treat every incoming sentence as permanently true and independent. When reality changes—for example:
1. *"Server A uses Python 3.10."* (Jan 2025, DevOps ticket)
2. *"Server A migrated to Python 3.12."* (Nov 2026, Deployment log)
3. *"Server A runs Python 3.13 in the experimental sandbox."* (Nov 2026, Engineer note)
4. *"Someone on Reddit claimed Server A runs Python 2.7."* (Nov 2026, Unverified rumor)

—naive retrieval mixes stale, contextual, and unreliable statements together, causing agents to hallucinate outdated or unsafe answers.

**The core decision MemoryMesh supports:**  
For each incoming statement (with optional source, trust score, timestamp, and context), compare it against related existing memories and decide **one of four outcomes**, plus update temporal validity and graph relationships:

| Decision | When It Applies | State & Graph Effect |
| :--- | :--- | :--- |
| **`REPLACE`** | New claim genuinely supersedes an existing memory for the same entity, attribute, and context (e.g., Python 3.10 -> 3.12 migration). | Old memory stays in history (`status = "superseded"`, `valid_to` closed); new memory becomes `active`; `SUPERSEDES` edge added; dependent memories flagged if linked via `DEPENDS_ON`. |
| **`MODIFY`** | New claim updates, refines, narrows, or corrects part of an existing memory without wholesale replacement (e.g., adding port/config details or correcting a parameter). | Prior version closed (`status = "modified"`, `valid_to` set); refined memory created inheriting unchanged fields; `MODIFIES` edge added. |
| **`COEXIST`** | Both old and new memories can be true simultaneously (different contexts like `prod` vs `sandbox`, distinct time periods, complementary attributes, or net-new non-conflicting knowledge). | Both remain `active`; `COEXISTS_WITH` edge added if related, or `CONTRADICTS` edge if genuinely conflicting without clear resolution authority. |
| **`REJECT`** | Incoming claim is unreliable (source trust below floor), invalid/unparseable, unsupported contradiction against higher-trust evidence, redundant duplicate, or prompt-injection/policy violation. | **Not** added to active `memories`; decision, reason, and input metadata are logged in `decision_events` for full auditability. |

> **Eval hygiene note on `COEXIST` (`is_novel` flag):** To prevent trivial unrelated sentences from inflating `COEXIST` accuracy, every eval case includes an `is_novel` flag. `COEXIST` precision/recall/F1 is scored **only on cases where related/conflicting candidates exist (`is_novel = false`)**, while net-new fact handling (`is_novel = true`) is reported as a separate slice.

### Labeling conventions
- **`MODIFY`** = new info adds to or refines an existing memory's claim.
- **`COEXIST`** = both can be true in different contexts, regions, environments, or time periods; also a new entity that depends on an existing one (store a `DEPENDS_ON` edge).
- **Out-of-order historical backfill** = an older-dated fact arriving later is stored as closed historical memory, labeled **`COEXIST`**.
- **Unsupported claims** = speculation, hearsay, or `"maybe"` with no evidence = **`REJECT`**.
- **Duplicates** = duplicate of an active memory = **`REJECT`**.

---

## 2. Target Users & Stakeholders

1. **AI Agent & Assistant Developers (Primary)**: Need a drop-in stateful memory API that resolves contradictions instead of returning conflicting RAG chunks.
2. **Operations / Engineering & Knowledge Teams (Secondary)**: Track evolving system facts, configurations, preferences, and policies with a verifiable timeline and source trail.
3. **Hackathon Judges & Reviewers**: Need clear evidence that the system actually solves conflict resolution, temporal queries, provenance, context isolation, and dependency tracking—with honest metrics and reproducible code.

---

## 3. Success Metrics & Evaluation Slices

### 3.1 Primary Model Metrics (Evaluated on Frozen `eval/test.jsonl`)
1. **4-Class Decision Accuracy & Macro-F1** across `{REPLACE, MODIFY, COEXIST, REJECT}`:
   - *Why Macro-F1 alongside Accuracy*: Class counts are uneven in realistic streams; Macro-F1 ensures failures on harder classes like `MODIFY` or `REJECT` cannot hide behind majority-class accuracy.
   - *Target (`ESTIMATE`)*: Beat the non-LLM `rule_baseline` by `>= +10` percentage points Macro-F1 and achieve overall Macro-F1 `>= 0.80` (`ESTIMATE`).
2. **Temporal Query Correctness**:
   - Accuracy on three query types over multi-step timelines:
     - **Current state** (*"Which Python version does Server A currently use?"* -> `3.12`)
     - **Historical / prior state** (*"Which version did Server A use before?"* -> `3.10`)
     - **Point-in-time (`as_of`)** (*"What was true on 2025-06-01?"* -> `3.10`)
   - *Target (`ESTIMATE`)*: `>= 0.85` exact-entity/value match on temporal benchmark queries.
3. **Context-Scoped Retrieval Precision**:
   - When querying with a context filter (e.g., `env=prod` vs `env=sandbox`), facts valid only in another context must not be returned as current truth.
   - *Target (`ESTIMATE`)*: `>= 0.90` context isolation accuracy (`0%` cross-context bleed on explicit context queries).

### 3.2 Guardrail Metrics (*All Targets `ESTIMATE`*)
- **Schema Validation & Fallback Safety**: `0%` unhandled JSON/LLM crashes; `100%` persisted records pass strict Pydantic contracts (fallback rate to rules tracked explicitly).
- **Provenance Completeness**: `100%` of stored memories and `decision_events` carry non-null `source_id`, `ingested_at`, `confidence`, `provider`, `model_version`, and `decision_engine`.
- **Prompt-Injection Bypass Rate**: `0%` unauthorized policy overrides or malformed decisions on adversarial injection cases.
- **Latency & Cost Budget**:
  - Ingestion p95 latency: `< 2.5s` (Gemini path, `ESTIMATE`), `< 50ms` (rule baseline/fallback, `ESTIMATE`).
  - Retrieval p95 latency: `< 100ms` (SQLite FTS5 + deterministic interval filter, `ESTIMATE`).

### 3.3 Required Evaluation Slices (Layer 6)
The evaluation report must report metrics per slice (not just one aggregate number):
1. Per-class `{REPLACE, MODIFY, COEXIST, REJECT}` precision, recall, F1.
2. **Related-candidate `COEXIST` (`is_novel = false`)** vs **net-new facts (`is_novel = true`)** (`COEXIST` accuracy is scored strictly on cases with conflicting/related candidates; novel-fact handling is reported separately).
3. **Paraphrased / implicit updates** (where exact keywords like `"migrated"` are absent—the main slice where LLM providers must beat rules).
4. **Temporal edge cases** (missing/ambiguous dates, explicit past dates arriving out of order where older `valid_from` becomes historical instead of superseding active truth, `as_of` boundary checks).
5. **Unreliable sources & duplicates** (low-trust rumors, exact/near duplicates).
6. **Adversarial / prompt-injection inputs** (instructions hidden inside claims or retrieved memories).

---

## 4. Error-Cost Matrix (Asymmetric Costs)

Not all wrong decisions hurt equally. Poisoning verified memory with an untrusted rumor or leaving stale facts active is far worse than confusing `MODIFY` with `REPLACE`:

| True \ Predicted | **`REPLACE`** | **`MODIFY`** | **`COEXIST`** | **`REJECT`** |
| :--- | :--- | :--- | :--- | :--- |
| **`REPLACE`** | **0 (Correct)** | **Medium Cost**: Old fact partially linked instead of cleanly superseded; timeline ambiguity. | **High Cost**: Both old & new stay active (`3.10` & `3.12` both "current"); agent gets contradictory answers. | **Medium-High Cost**: Valid state update dropped; memory permanently stale. |
| **`MODIFY`** | **Medium Cost**: Prior qualifiers/details lost via full replacement instead of refinement. | **0 (Correct)** | **Medium-High Cost**: Refinement stored separately from parent fact; fragmented context. | **Medium Cost**: Valid refinement dropped; memory stays incomplete. |
| **`COEXIST`** | **High Cost**: Context-valid fact falsely erased from active state (e.g., `sandbox` overwrites `prod`). | **Medium-High Cost**: Distinct context facts improperly merged together. | **0 (Correct)** | **Medium Cost**: Valid parallel/new knowledge lost. |
| **`REJECT`** | **CRITICAL Cost (Data Poisoning)**: Untrusted rumor or prompt injection overwrites verified truth. | **CRITICAL Cost (Corruption)**: Untrusted claim mutates verified memory. | **High Cost (Pollution)**: Rumor/injection enters active memory and surfaces in retrieval. | **0 (Correct)** |

**Design consequence driven by this matrix:**
Because **false-accept on `REJECT`** is *Critical* and **stale `COEXIST` on `REPLACE`** is *High*, MemoryMesh uses **deterministic trust/policy gates BEFORE the LLM** for `REJECT` safety, and focuses LLM prompting + candidate retrieval on distinguishing `REPLACE` vs `MODIFY` vs `COEXIST`.

---

## 5. Simple Non-LLM Baseline to Beat

Before trusting Gemini, Day 1 delivers a zero-LLM deterministic **`rule_baseline`**:
1. **Extraction**: Regex & dependency-light syntactic rules extract `(subject, predicate, object)` from common patterns (`"<X> uses <Y>"`, `"<X> migrated to <Y>"`, `"in <context>, <X> ..."`), plus ISO/relative date parsing and explicit negation cues.
2. **Candidate lookup**: SQLite `FTS5` + normalized subject match within namespace.
3. **Decision rules**:
   - If `source.trust_score < MIN_TRUST_THRESHOLD` or text fails validity/injection checks -> **`REJECT`**.
   - If exact normalized triple already active from same/lower trust -> **`REJECT`** (redundant duplicate).
   - If same `(subject, predicate)` and **different explicit `context`** -> **`COEXIST`**.
   - If same `(subject, predicate, context)` and update/supersession cue (`migrated to`, `updated to`, `switched to`, `replaced by`, `no longer`): if incoming `valid_from` is older than the active memory's `valid_from`, insert as historical without superseding; otherwise -> **`REPLACE`**.
   - If same `(subject, predicate, context)` and refinement cue (`also`, `including`, `with port`, `clarification`) -> **`MODIFY`**.
   - Otherwise -> **`COEXIST`**.

**Projected baseline behavior (`ESTIMATE` — unmeasured until Day 1 run):**
- Strong (`~80–90%` `ESTIMATE`) on clean, templated updates and explicit trust-floor rejections.
- Weak (`~35–55%` `ESTIMATE`) on natural paraphrases (*"Server A upgraded its runtime from 3.10 to 3.12 last Tuesday"* vs *"We're now standardizing Server A on Python 3.12"*), implicit semantic contradictions (*"lives in Berlin"* -> *"relocated to Tokyo"*), and distinguishing partial `MODIFY` refinements from `REPLACE`.
- **Rule to ship LLM mode**: Configured providers in `LLMGateway` must be measured individually against `rule_baseline` on the **dev** split during iteration and on the **frozen test** split at final check, especially on paraphrased conflicts and `MODIFY`/`COEXIST` separation.

---

## 6. Constraints, Assumptions & Day 1–2 Feasibility Checks

| Assumption | Risk if Wrong | < 1-Day Verification Test |
| :--- | :--- | :--- |
| Subject/keyword + FTS5 retrieves the true conflicting candidate in Top-K | Missed candidate turns `REPLACE` into silent `COEXIST` | Run candidate recall@5 on `eval/dev.jsonl` on Day 2; skip embeddings unless measured recall@5 < 0.90. |
| Verified free-tier LLM providers reliably follow our 4-decision + claim Pydantic schema | High fallback/cooldown rate nullifies LLM gains | Verify live model lists on Day 1 and test `LLMGateway` across `eval/dev.jsonl` on Day 2, logging per-provider parse/retry/fallback rates. |
| Explicit context + date normalization rules handle demo & benchmark timelines cleanly | Temporal `as_of` queries return wrong versions | Run deterministic unit tests for overlapping, open-ended, missing/ambiguous, and out-of-order intervals on Day 1. |
| ~40 `dev` and ~20 frozen `test` hand-verified cases cover all slices without leakage | Overfitting rules/prompts or untrusted labels | Developer hand-verifies every label (marking any LLM-drafted items explicitly); lock `eval/test.jsonl` checksum and enforce zero entity overlap across splits. |

---

## 7. Non-Goals (Explicitly Out of Scope for Dec 6 Hackathon)

To guarantee a complete, tested, defensible system in 5 days for a solo developer, MemoryMesh will **NOT** build:
1. Multi-tenant SaaS auth (OAuth/Clerk/RBAC) or user account management (uses simple `namespace` scoping).
2. External graph databases (Neo4j) or external vector databases (Qdrant/Pinecone/Weaviate).
3. Custom model training, fine-tuning, or local GPU self-hosting.
4. Full open-domain multi-hop deductive theorem proving across arbitrary N-hop chains (we support direct 1-hop `DEPENDS_ON` impact flagging and graph visualization).
5. Multimodal ingestion (PDF/image/audio/video memory extraction) — text + structured metadata only for v1.
6. Distributed caching, horizontal autoscaling, Kubernetes, or continuous production drift pipelines (listed as Future Work).
