# MemoryMesh Frozen Test Evaluation Report (`eval/test.jsonl`)

> [!IMPORTANT]
> **Single-Shot Frozen Test Disclosure**: `eval/test.jsonl` (20 human-verified cases) was executed **once** per baseline/provider after the `pre-test-freeze` freeze. No prompts, rules, `policy.py`, eval labels, or thresholds were modified after inspecting these results. Zero transport-error re-runs were needed.

---

## 1. Preconditions Verified

1. **Frozen Checksum (`eval/test.sha256`)**: Verified exact match prior to evaluation:
   - Expected & Observed SHA-256: `6213fbf27229c9477a5f9f328df96b267d7e6312cdf6ff73a8d83582615d583c` (`test.jsonl`)
2. **Freeze Git Tag**: `pre-test-freeze` exists on commit `bfafdb9` (`bfafdb9268d27d3364b14feb22946d36aa204fa6`).
3. **Frozen Prompt Defaults**: Verified `Settings` and `get_settings()` resolve `MEMORYMESH_EXTRACT_PROMPT_NAME="extract_v1"` and `MEMORYMESH_DECIDE_PROMPT_NAME="decide_v2"`.
4. **Separate Per-Provider Execution & Re-Run Policy**: Each engine/provider ran separately with `--allow-frozen-test` and no cross-provider failover (`allow_failover=False`). Neither `groq` nor `gemini` required a transport re-run (`groq` recovered 4 inline HTTP `429` waits cleanly; `gemini` had `0` errors).
5. **Disabled / Unavailable Providers (Not Evaluated on Test)**:
   - `nvidia_nim` (`nvidia/nemotron-3.5-lightning-30b-a3b`): Supported via API, disabled in default failover (`100/101` stage calls failed on `dev`).
   - `mistral` & `huggingface`: Unavailable on free tier (HTTP `402` Payment Required).
   - `openrouter`: Daily free quota exhausted (HTTP `429`).
   - `github_models`: Retired July 30, 2026.

---

## 2. Exact Commands Run

```powershell
# 1. Trivial baseline
uv run python -m memorymesh.eval.run --split test --engine always_coexist --allow-frozen-test --json-out runs/eval_test_always_coexist.json

# 2. Deterministic rule baseline
uv run python -m memorymesh.eval.run --split test --engine rule_baseline --allow-frozen-test --json-out runs/eval_test_rule_baseline.json

# 3. Groq (openai/gpt-oss-120b)
uv run python -m memorymesh.eval.run --split test --engine llm --provider groq --sleep-seconds 6 --allow-frozen-test --json-out runs/eval_test_groq.json

# 4. Google Gemini (gemini-3.5-flash-lite, sleep 6s)
uv run python -m memorymesh.eval.run --split test --engine llm --provider gemini --sleep-seconds 6 --allow-frozen-test --json-out runs/eval_test_gemini.json
```

---

## 3. Summary Results (`x/20`, Per-Class Counts, Temporal & Reliability)

Class distribution across the 20 test cases: **`REPLACE` = 4**, **`MODIFY` = 4**, **`COEXIST` = 9** (`4` non-novel + `5` novel), **`REJECT` = 3**.
Target invariants: **`ooo_ok`** (`test_07` out-of-order historical backfill, 1 target) and **`imp_ok`** (`test_03` dependency impact alert, 1 target).

| Engine / Provider (`extract_v1+decide_v2` for LLMs) | Overall (`x/20`) | Macro-F1 *(non-novel)* | `REPLACE` (`x/4`) | `MODIFY` (`x/4`) | `COEXIST` (`x/9`) *(non-novel / novel)* | `REJECT` (`x/3`) | `ooo_ok` *(all / target)* | `imp_ok` *(all / target)* | Recall@5 | Temporal (`x/3`) | Call p50 / p95 (ms, excl. waits) | Case Execution Counts (`x/20`: Live / Guard / Fallback) | Errors (`401/429/JSON/Trunc`) |
| :--- | :---: | ---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: |
| `always_coexist` *(trivial)* | **10/20** (`0.5000`) | 0.3176 | 0/4 | 0/4 | 9/9 *(4/4, 5/5)* | 2/3 | 19/20 (`0/1`) | 19/20 (`0/1`) | 13/13 (`1.0000`) | 1/3 (`0.3333`) | 1.3 / 2.5 | `0` live / `2` `policy_guard` / `18` `always_coexist` | 0/0/0/0 |
| `rule_baseline` | **11/20** (`0.5500`) | 0.3750 | 0/4 | 0/4 | 9/9 *(4/4, 5/5)* | 3/3 | 19/20 (`0/1`) | 19/20 (`0/1`) | 13/13 (`1.0000`) | 1/3 (`0.3333`) | 1.4 / 2.0 | `0` live / `2` `policy_guard` / `18` `rule_baseline` | 0/0/0/0 |
| `llm:groq` (`openai/gpt-oss-120b`) | **15/20** (`0.7500`) | 0.7500 | 2/4 | 2/4 | 9/9 *(4/4, 5/5)* | 3/3 | 19/20 (`0/1`) | **20/20 (`1/1`)** | 13/13 (`1.0000`) | 2/3 (`0.6667`) | 1517.0 / 2344.0 *(n=36)* | **`18/20` live `llm:groq` + `2/20` `policy_guard` + `0/20` `rule_fallback`** (`40` live calls, `13` same-run extract cache hits, `0` fallbacks) | 0/4/0/0 |
| `llm:gemini` (`gemini-3.5-flash-lite`) | **19/20** (`0.9500`) | **0.9365** | **3/4** | **4/4** | **9/9** *(4/4, 5/5)* | **3/3** | **20/20 (`1/1`)** | **20/20 (`1/1`)** | **13/13 (`1.0000`)** | 2/3 (`0.6667`) | **1221.0 / 2696.0** *(n=36)* | **`18/20` live `llm:gemini` + `2/20` `policy_guard` + `0/20` `rule_fallback`** (`36` live calls, `13` same-run extract cache hits, `0` fallbacks) | **0/0/0/0** |

> [!NOTE]
> `cache_hits=13` on both `groq` and `gemini` reflects intra-run deduplication only: `eval/run.py` extracts claims once for the `Recall@5` candidate check (on the 13 cases with `expected_candidate_refs`) and reuses that same extract during `pipeline.ingest_text(...)`. Both providers started from zero cached test artifacts (`0` prior cache hits).

---

## 4. Every Failing Case (Expected vs Predicted)

### A. `llm:gemini` (`gemini-3.5-flash-lite`) — **1 Failure** (`19/20`)

| Case ID | Expected | Predicted | `ooo_ok` | `imp_ok` | Reason Observed |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **`test_16`** `[hard]` | `REPLACE` | `COEXIST` (`is_novel=True`) | `True` | `True` | *"The incoming claim describes a net-new entity or topic (overnight_parcel_contract with department logistics) that does not match the subject or context of the stored medical parcels or freight broker memories."* |

- **Failing temporal query (1/3)**: `tq_test_03` (`case=test_16`, `"Which courier_partner do we currently use?"`) -> `results=1, missing=['NorthStar'], forbidden=['BlueWing']` (caused directly by `test_16` missing `REPLACE`).

### B. `llm:groq` (`openai/gpt-oss-120b`) — **5 Failures** (`15/20`)

| Case ID | Expected | Predicted | `ooo_ok` | `imp_ok` | Reason Observed |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **`test_07`** `[hard]` | `COEXIST` | `COEXIST` (`is_novel=False`) | **`False`** | `True` | Decision matched `COEXIST` (*"...temporally prior to the existing active firmware records, so it coexists as a historical entry."*), **but** the stored memory stayed `status="active"` with `valid_to=null` (see Bug Report below). |
| **`test_16`** `[hard]` | `REPLACE` | `COEXIST` (`is_novel=True`) | `True` | `True` | Extracted `subject="parcel_contract"` vs `test_15`'s `"courier_partner"`, treating carrier migration as a novel entity. |
| **`test_17`** `[hard]` | `MODIFY` | `COEXIST` (`is_novel=True`) | `True` | `True` | Extracted `subject="NorthStar Express"`, treating cold-chain requirement as unrelated to `"parcel_contract"`. |
| **`test_19`** `[hard]` | `REPLACE` | `COEXIST` (`is_novel=True`) | `True` | `True` | Extracted `subject="visa_policy"` vs `test_18`'s `"travel_desk"`, treating the shortened window as a new entity. |
| **`test_20`** `[easy]` | `MODIFY` | `COEXIST` (`is_novel=False`) | `True` | `True` | With `test_18` (`14 days`) still active alongside `test_19` (`7 business days`), predicted `COEXISTS_WITH` instead of `MODIFY`. |

- **Failing temporal query (1/3)**: `tq_test_03` (`case=test_16`) -> `results=1, missing=['NorthStar'], forbidden=['BlueWing']`.

### C. `rule_baseline` — **9 Failures** (`11/20`)

| Case ID | Expected | Predicted | `ooo_ok` | `imp_ok` |
| :--- | :--- | :--- | :---: | :---: |
| **`test_03`** `[hard]` | `REPLACE` | `COEXIST` | `True` | **`False`** |
| **`test_04`** `[hard]` | `MODIFY` | `COEXIST` | `True` | `True` |
| **`test_07`** `[hard]` | `COEXIST` | `COEXIST` | **`False`** | `True` |
| **`test_10`** `[hard]` | `MODIFY` | `COEXIST` | `True` | `True` |
| **`test_13`** `[hard]` | `REPLACE` | `COEXIST` | `True` | `True` |
| **`test_16`** `[hard]` | `REPLACE` | `COEXIST` | `True` | `True` |
| **`test_17`** `[hard]` | `MODIFY` | `COEXIST` | `True` | `True` |
| **`test_19`** `[hard]` | `REPLACE` | `COEXIST` | `True` | `True` |
| **`test_20`** `[easy]` | `MODIFY` | `COEXIST` | `True` | `True` |

- **Failing temporal queries (2/3)**: `tq_test_01` (`test_03`: `results=0, missing=['2.1']`) and `tq_test_03` (`test_16`: `results=1, missing=['NorthStar'], forbidden=['BlueWing']`).

### D. `always_coexist` — **10 Failures** (`10/20`)

- Same 9 failures as `rule_baseline` above, plus **`test_09`** (`expected=REJECT`, `predicted=COEXIST`) because `always_coexist` does not perform exact/near-duplicate rejection.
- Same 2 failing temporal queries: `tq_test_01`, `tq_test_03`.

---

## 5. Bugs & Failure Diagnostics Found (Reported Only — No Code Changed)

### Bug 1: `_find_out_of_order_conflicts()` in `src/memorymesh/engine/policy.py` misses linked non-active targets after `MODIFY` + minor predicate drift (`test_07` on Groq)

1. **Observed trace (`eval_test_groq.jsonl`)**:
   - `test_01` (`2025-04-01`) and `test_03` (`2026-10-15`) stored `amr_fleet_alpha` with `predicate_key="firmware_version"`; `test_03` (`mem_f84921e5b121`) superseded `test_01`.
   - `test_04` (`2026-10-20`) classified as `MODIFY` on `mem_f84921e5b121` (`lidar_settings`), closing `mem_f84921e5b121` to **`status="modified"`** and creating active leaf `mem_fa6b382d5ec5` (`root_memory_id="mem_f84921e5b121"`, `predicate_key="lidar_settings"`).
   - `test_07` (`2024-08-01`) extracted `subject_key="amr_fleet_alpha"` and **`predicate_key="lidar_firmware_version"`** (`!= "firmware_version"`). Groq correctly classified it as `COEXIST` (`COEXISTS_WITH`), targeting `mem_f84921e5b121` with explicit out-of-order historical reasoning.
2. **Why `policy.py` failed to close the interval**:
   - `_find_out_of_order_conflicts()` (`policy.py` lines 190–234) requires **exact** `cand.predicate_key == incoming_pred` for both active lookup and lineage fallback, which fails on minor predicate drift (`firmware_version` vs `lidar_firmware_version`).
   - Its linked-target bypass (`policy.py` lines 202–211) tolerates predicate drift **only when `target.status == "active"`**, so targeting the already-`modified` `mem_f84921e5b121` failed to resolve its active descendant `mem_fa6b382d5ec5`, leaving `test_07` `active` with `valid_to=null` (`ooo_ok=False`).
   - *(On Gemini, `test_03` and `test_07` both extracted `"lidar_firmware"` and targeted the `"active"` leaf, so `test_07` closed cleanly at `2025-04-01T00:00:00Z`.)*

### Root Cause 2: `test_16` Subject / Context Drift (`extract_v1` -> `decide_v2`, Both Groq and Gemini)

- `Recall@5` was `13/13 (1.0000)` on both models (`test_15` was retrieved into `<stored_memory_data>`), so retrieval is not the bottleneck.
- However, `extract_v1` extracted `subject="courier_partner"` (Groq) or `"overnight medical parcels"` (Gemini) on `test_15`, then extracted `subject="parcel_contract"` (Groq) or `"overnight_parcel_contract"` + extra context `{"department": "logistics"}` (Gemini) on `test_16`. Because subjects differed (and context drifted on Gemini), `decide_v2` treated `test_16` as a net-new entity (`COEXIST`).
