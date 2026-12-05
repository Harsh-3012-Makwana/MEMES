# Experiments Log — MemoryMesh

> **Honesty Rule**: Only **measured** outputs from `uv run python -m memorymesh.eval.run` are recorded below. No estimates or unverified provider numbers appear in results tables.  
> **Eval Hygiene**: `eval/test.jsonl` (SHA-256 locked in `eval/test.sha256`) is untouched during development; all runs below use `eval/dev.jsonl` (40 cases, 20 distractor memories seeded per sequence; `dev_*` rows now carry `verified=true, reviewed_by="human"`, `dev_26` labeled `MODIFY`).  
> **Retired Providers**: `github_models` is marked retired in config defaults (`disabled`, excluded from active failover): `"retired July 30, 2026, catalog returns a static OK stub"`.

---

## Run 1 — Day 1 & Day 2 Non-LLM Baselines (`eval/dev.jsonl`, pre-`dev_26` relabel)

- **Date**: 2026-12-01
- **Split**: `dev` (40 cases prior to `dev_26` `COEXIST -> MODIFY` update, 6 sequences, 20 background distractors seeded per sequence)
- **Prompts**: `none` (rule / trivial baselines)
- **Command**: `uv run python -m memorymesh.eval.run --split dev --engine llm`

### Measured Comparison Table

| Engine / Provider | Accuracy | Macro-F1 (non-novel) | COEXIST F1 | Novel Acc | Recall@5 | Temporal Acc | p95 (ms) | Fallbacks | Tokens | Prompts |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `always_coexist` (trivial) | 0.5250 | 0.3018 | 0.5405 | 1.0000 | 0.9630 | 0.4000 | 1.1 | 0 | 0 | `none` |
| `rule_baseline` | 0.6000 | 0.4740 | 0.5882 | 1.0000 | 0.9630 | 0.4000 | 1.1 | 0 | 0 | `none` |

### Key Measured Findings
1. **Candidate `recall@5` with 20 distractors**: `26/27 (0.9630)` (`>= 0.90` threshold -> skip embeddings).
2. **`rule_baseline` vs trivial `always_coexist`**: `+7.5` pts overall accuracy (`0.6000` vs `0.5250`) and `+17.2` pts Macro-F1 (`0.4740` vs `0.3018`), driven by catching templated `REPLACE`/`MODIFY`/`REJECT` cases.
3. **Failure concentration**: `rule_baseline` scored `22/23 (0.9565)` on `difficulty:easy` vs `2/17 (0.1176)` on `difficulty:hard`, failing primarily on natural paraphrases (`1/11`), multi-phrase `MODIFY` refinements (`1/6`), speculative `REJECT` (`dev_07`), paraphrased duplicates (`dev_14`), and out-of-order predicate mismatches (`dev_08`, `dev_36`).

---

## Run 2 — Per-Provider Live Dev Evaluation (`eval/dev.jsonl`, `extract_v1` + `decide_v1`)

- **Date**: 2026-12-01
- **Split**: `dev` (40 verified cases with `dev_26=MODIFY`, 6 sequences, 20 distractors seeded per sequence)
- **Prompt versions**: `extract_v1` + `decide_v1`
- **Command**:
  ```powershell
  uv run python -m memorymesh.eval.run --split dev --engine llm --providers groq,gemini,mistral,openrouter --json-out runs/eval_dev_suite_v1.json
  ```
- **Model Configs**:
  - `groq`: `openai/gpt-oss-120b` (`max_tokens=1500`, `reasoning_effort=low`, `sleep=6.0s`)
  - `gemini`: `gemini-3.5-flash` (`max_tokens=1500`, `reasoning_effort=low` via `ThinkingConfig(LOW)`, `sleep=4.5s`)
  - `mistral`: `mistral-small-2603` (`max_tokens=512`, `reasoning_effort=none`, `sleep=1.5s`)
  - `openrouter`: `google/gemma-4-31b-it:free` (`max_tokens=1500`, `reasoning={"effort":"low"}`, `sleep=3.2s`, partial cap `<=44`)

### Measured Comparison Table

| Engine / Provider | Cases | Accuracy | Macro-F1 (non-novel) | COEXIST F1 | Novel Acc | Recall@5 | Temporal Acc | p95 (ms) | Live Calls | Fallbacks | Err (401/429/JSON/Trunc) | Tokens | Prompts |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | :--- |
| `always_coexist` (trivial) | 40/40 | 0.5000 | 0.2917 | 0.5000 | 1.0000 | 0.9630 | 0.4000 | 0.8 | 0 | 0 | 0/0/0/0 | 0 | `none` |
| `rule_baseline` | 40/40 | 0.5750 | 0.4544 | 0.5455 | 1.0000 | 0.9630 | 0.4000 | 0.7 | 0 | 0 | 0/0/0/0 | 0 | `none` |
| `llm:groq (openai/gpt-oss-120b)` | 40/40 | 0.7250 | 0.6564 | 0.6923 | 1.0000 | 1.0000 | 0.6000 | 69090.4 | 77 | 0 | 0/3/0/0 | 148237 | `extract_v1+decide_v1` |
| `llm:gemini (gemini-3.5-flash)` *(partial)* | 18/40 | 0.7778 | 0.7560 | 0.6667 | 1.0000 | 0.9167 | 0.8000 | 69371.7 | 42 | 16 | 0/5/0/0 | 44545 | `extract_v1+decide_v1` |
| `llm:mistral (mistral-small-2603)` *(all HTTP 402 -> `rule_fallback`)* | 40/40 | 0.5750 | 0.4544 | 0.5455 | 1.0000 | 0.9630 | 0.4000 | 3555.8 | 101 | 101 | 0/0/0/0 *(3×402)* | 0 | `extract_v1+decide_v1` |
| `llm:openrouter (google/gemma-4-31b-it:free)` *(rejected call #1)* | 0/40 | n/a | n/a | n/a | n/a | n/a | n/a | n/a | 0 ok (1 HTTP 429) | 0 | 0/1/0/0 | 0 | `extract_v1+decide_v1` |

### Outbound HTTP Requests & Error Breakdown (`runs/eval_dev_*.jsonl`)

- **`groq` (`openai/gpt-oss-120b`)**: `77` outbound HTTP calls (`74` `ok`, `3` transient `429 rate_limit` recovered cleanly after `Retry-After` wait; `0` case fallbacks; `0` `401`, `0` `bad_json`, `0` `truncated`). Failing cases (`11/40`): `dev_03` (`REPLACE -> COEXIST`, `imp_ok=False`), `dev_04`/`dev_11`/`dev_18`/`dev_25`/`dev_26`/`dev_33`/`dev_40` (all `7/7` `MODIFY -> COEXIST`), `dev_08`/`dev_36` (`ooo_ok=False` because predicted `COEXIST` directly rather than triggering chronological `policy.py` backfill closure), `dev_39` (`REPLACE` OK, `imp_ok=False`).
- **`gemini` (`gemini-3.5-flash`)**: `28` outbound HTTP calls (`22` `ok`, `1` `timeout` HTTP 504, `5` `rate_limit` HTTP 429 -> stopped at `18/40` cases with `5` of the `18` completed cases served by `rule_fallback` and `16` fallback step entries; `0` `401`, `0` `bad_json`, `0` `truncated`). Failing cases (`4/18`): `dev_07` (`rule_fallback` `REJECT -> COEXIST`), `dev_08` (`rule_fallback` `ooo_ok=False`), `dev_11` (`MODIFY -> COEXIST`), `dev_18` (`MODIFY -> COEXIST`).
- **`mistral` (`mistral-small-2603`)**: `3` outbound HTTP calls (`3` `http_error` HTTP `402` Payment Required -> `0` live model completions, `101` fallback calls mirroring `rule_baseline`'s `17` failures). Not representative of Mistral model quality due to HTTP `402`.
- **`openrouter` (`google/gemma-4-31b-it:free`)**: `1` outbound HTTP call (`1` `rate_limit` HTTP `429` -> rejected on call #1, `0` completed cases).

### Main Measured Takeaways (Before Prompt/Policy Iteration)

1. **`groq` (`openai/gpt-oss-120b`) completed 40/40 with zero JSON/truncation failures**, beating `rule_baseline` by **`+15.0` pts Accuracy (`0.7250` vs `0.5750`)**, **`+20.2` pts Macro-F1 (`0.6564` vs `0.4544`)**, and achieving **`1.0000` `Recall@5` (`27/27`)**, **`1.0000` `REJECT` F1 (`6/6`)**, and **`0.9333` `REPLACE` F1 (`7/8`)**.
2. **Primary failure mode to fix next**: **`MODIFY` recall is `0/7` on Groq** (and `1/3` on partial Gemini) because `decide_v1.md` leads models to classify attribute-level refinements (`follower_reads`, `offline_materialization_schedule`, `swift_concurrency`, `dual_key_grace_period`) as novel independent `COEXIST` attributes rather than `MODIFY`; and out-of-order 2024 backfill (`dev_08`, `dev_36`) needs `policy.py` / `pipeline.py` to close historical intervals cleanly even when the LLM proposes `COEXIST`.

---

## Run 3 — Deterministic Policy/Latency Fixes & `decide_v2` vs `decide_v1` on Groq (`eval/dev.jsonl`)

> [!IMPORTANT]
> **Dev-Tuning Disclosure**: `prompts/decide_v2.md` was crafted and tuned while inspecting `eval/dev.jsonl` failure modes (`dev_03`, `MODIFY` recall, and out-of-order cases). Therefore `dev` numbers below measure dev progress only; **only the frozen `eval/test.jsonl` run is the honest unbiased benchmark number**.

- **Date**: 2026-12-01
- **Smoke Test Snapshot (enabled non-retired providers)**:
  - `groq` (`openai/gpt-oss-120b`): `PASS` (`596ms`)
  - `nvidia_nim` (`nvidia/nemotron-3.5-lightning-30b-a3b`): `PASS` (`2494ms`)
  - `gemini` (`gemini-3.5-flash-lite`): `PASS` (`663ms`)
  - `openrouter` (`google/gemma-4-31b-it:free`): `PASS` (`4871ms`)
  - `huggingface` (`meta-llama/Llama-3.3-70B-Instruct`): `FAIL` (`error=402`)
  - `mistral` (`mistral-small-2603`): `FAIL` (`error=402`)
  - `github_models`: retired July 30, 2026 (`catalog returns a static OK stub`), disabled and excluded from active failover.
  - `cerebras`: key absent (`disabled`).
- **Commands**:
  ```powershell
  uv run python -m memorymesh.eval.run --split dev --engine llm --provider groq --decide-prompt decide_v1 --replay-only --json-out runs/eval_dev_groq_v1_recheck.json
  uv run python -m memorymesh.eval.run --split dev --engine llm --provider groq --decide-prompt decide_v2 --sleep-seconds 6.0 --json-out runs/eval_dev_groq_v2.json
  ```

### Measured Groq `decide_v1` vs `decide_v2` Comparison Table (`eval/dev.jsonl`, 40 cases)

| Engine / Prompt | Cases | Accuracy | Macro-F1 (non-novel) | REPLACE Recall | MODIFY Recall | COEXIST Recall (non-novel) | REJECT Recall | `ooo_ok` (all / targets) | `imp_ok` (all / targets) | Temporal Acc | Call p50 / p95 (ms, excl. waits) | Tokens | Err (401/429/JSON/Trunc) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: | ---: | :---: | ---: | :---: |
| `always_coexist` (trivial) | 40/40 | 0.5000 | 0.2917 | 0.0000 (0/8) | 0.0000 (0/7) | 1.0000 (9/9) | 0.5000 (3/6) | 38/40 (`0/2`) | 38/40 (`0/2`) | 0.4000 | 0.7 / 1.1 | 0 | 0/0/0/0 |
| `rule_baseline` | 40/40 | 0.5750 | 0.4544 | 0.1250 (1/8) | 0.1429 (1/7) | 1.0000 (9/9) | 0.6667 (4/6) | 38/40 (`0/2`) | 38/40 (`0/2`) | 0.4000 | 0.7 / 1.2 | 0 | 0/0/0/0 |
| `llm:groq decide_v1` *(Run 2 pre-fix)* | 40/40 | 0.7250 | 0.6564 | 0.8750 (7/8) | 0.0000 (0/7) | 1.0000 (9/9) | 1.0000 (6/6) | 38/40 (`0/2`) | 38/40 (`0/2`) | 0.6000 | *(polluted by waits: p95 69090.4)* | 148237 | 0/3/0/0 |
| `llm:groq decide_v1` *(post-Step-4 replay)* | 40/40 | 0.8000 | 0.6564 | 0.8750 (7/8) | 0.0000 (0/7) | 1.0000 (9/9) | 1.0000 (6/6) | **40/40 (`2/2`)** | 39/40 (`1/2`) | 0.6000 | **1084.0 / 1548.0** | 148237 | 0/0/0/0 *(replayed)* |
| `llm:groq decide_v2` *(live, cache `extract_v1`)* | 40/40 | **0.9500** | **0.9333** | **1.0000 (8/8)** | **0.7143 (5/7)** | **1.0000 (9/9)** | **1.0000 (6/6)** | **40/40 (`2/2`)** | **40/40 (`2/2`)** | **0.7000** | **1172.0 / 1839.0** | 198568 | 0/9/0/0 *(0 fallbacks)* |

### Diagnosis of `dev_39` & Key Measured Findings

1. **Why `dev_39` missed `imp_ok` in Run 2**: On `dev_38` (`"rate_limiter depends on cache_cluster..."`), `extract_v1` correctly extracted `predicate="depends_on"` and `depends_on_subjects=["cache_cluster"]`, and `dev_37` (`cache_cluster`) was present in candidates (`Recall@5=1.0000`). However, `decide_v1` returned `decision="COEXIST", is_novel=true, dependency_targets=[]`. Because `policy.py` previously materialized `DEPENDS_ON` edges ONLY from `proposal.dependency_targets`, no `DEPENDS_ON` edge existed in SQLite when `dev_39` (`REPLACE` on `cache_cluster`) ran `_get_impacted_dependents`. Deterministic candidate matching on `claim.depends_on_subjects` in `policy.py`/`pipeline.py` plus transitive `MODIFIES`/`SUPERSEDES` lineage traversal in `store.py` fixed both `dev_39` (`imp_ok=True`) and `MODIFY` chains.
2. **Out-of-order deterministic backfill**: Closing historical intervals `[valid_from, active.valid_from)` with `status="superseded"` whenever an active candidate shares `(subject, predicate, compatible context)` (or is linked in `target_memory_ids` on the same subject) — even when the LLM predicts `COEXIST` — immediately fixed `dev_08` and `dev_36` (`ooo_ok` `0/2 -> 2/2`) without overwriting active `CockroachDB` or `OpenSearch` memories.
3. **`decide_v2` prompt impact (`0.8000 -> 0.9500` Accuracy, `0.6564 -> 0.9333` Macro-F1)**: Clarifying `MODIFY` vs `COEXIST` on same-subject/same-context refinements lifted `MODIFY` recall from **`0/7` (`0.0000`) -> `5/7` (`0.7143`)** (Precision `1.0000`, F1 `0.8333`) and fixed `dev_03` (`REPLACE -> REPLACE`, raising `REPLACE` recall to `8/8 = 1.0000` and `imp_ok` to `2/2`). Remaining `2` failures on `dev` are `dev_18` (`extract_v1` extracted `subject="Priya"` vs `dev_17` `subject="Maya"`) and `dev_26` (Swift 6 strict concurrency setting on `ios_client`).
4. **Latency measurement hygiene**: Excluding `sleep_seconds` and `429 Retry-After` waits gives clean successful single-call API latencies (`n=74`: `p50=1084.0ms, p95=1548.0ms` on `v1`, `p50=1172.0ms, p95=1839.0ms` on `v2`; per-case non-wait ingest `p50=2362.2ms, p95=3529.4ms` on `v2`). Note `decide_v2`'s longer prompt (~3.7k tokens/call) hit 9 transient HTTP `429` TPM limits against Groq's free tier, all recovered cleanly via `Retry-After` backoff with `0` fallbacks.

---

## Run 4 — Frozen `decide_v2` Multi-Provider Dev Eval (`eval/dev.jsonl`, 40 cases)

- **Date**: 2026-12-02
- **Frozen Default Config**: `MEMORYMESH_EXTRACT_PROMPT_NAME=extract_v1`, `MEMORYMESH_DECIDE_PROMPT_NAME=decide_v2` (from Run 3 onward).
- **Exact Command**:
  ```powershell
  uv run python -m memorymesh.eval.run --split dev --engine llm --providers nvidia_nim,gemini,openrouter --sleep-seconds 3.0 --openrouter-max-calls 44 --json-out runs/eval_dev_part1_suite.json
  ```
- **Disabled Providers (not benchmarked)**: `mistral` and `huggingface` are **unavailable on free tier** (HTTP `402` Payment Required; disabled in config). `github_models` is retired (July 30, 2026) and removed from active failover.

### Measured Per-Provider Table Next to Groq `decide_v2` & `rule_baseline` (`eval/dev.jsonl`, 40 cases)

| Provider / Engine (`decide_v2` unless noted) | Cases | Accuracy | Macro-F1 (non-novel) | REPLACE Recall | MODIFY Recall | COEXIST Recall (non-novel) | REJECT Recall | `ooo_ok` (all / targets) | `imp_ok` (all / targets) | Temporal Acc | Call p50 / p95 (ms, excl. waits) | Errors (`401/429/JSON/Trunc/Timeout/Other`) | Live vs Fallback Breakdown (40 cases) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: | ---: | :---: | :---: | :--- |
| `rule_baseline` (`none`) | 40/40 | 0.5750 | 0.4544 | 0.1250 (1/8) | 0.1429 (1/7) | 1.0000 (9/9) | 0.6667 (4/6) | 38/40 (`0/2`) | 38/40 (`0/2`) | 0.4000 | 1.0 / 1.2 | 0/0/0/0/0/0 | Deterministic baseline (`0` LLM) |
| `groq` (`openai/gpt-oss-120b`, *Run 3 baseline*) | 40/40 | **0.9500** | **0.9333** | **1.0000 (8/8)** | **0.7143 (5/7)** | **1.0000 (9/9)** | **1.0000 (6/6)** | **40/40 (`2/2`)** | **40/40 (`2/2`)** | **0.7000** | 1172.0 / 1839.0 | 0/9/0/0/0/0 | `37/40` live `llm:groq` + `3/40` `policy_guard` (**0 fallbacks**) |
| `gemini` (`gemini-3.5-flash-lite`) *(had fallbacks)* | 40/40 | 0.8500 | 0.8154 | 0.6250 (5/8) | 0.7143 (5/7) | 1.0000 (9/9) | 0.8333 (5/6) | **40/40 (`2/2`)** | 39/40 (`1/2`) | 0.6000 | 1201.0 / 1886.0 *(n=46)* | 0/0/0/0/0/3 *(HTTP 503)* | **`22/40` live `llm:gemini` + `3/40` `policy_guard` + `15/40` `rule_fallback`** (`84` live stage attempts, `17` extract cache hits, `38` stage fallbacks) |
| `nvidia_nim` (`nvidia/nemotron-3.5-lightning-30b-a3b`) *(had fallbacks)* | 40/40 | 0.5750 | 0.4544 | 0.1250 (1/8) | 0.1429 (1/7) | 1.0000 (9/9) | 0.6667 (4/6) | 38/40 (`0/2`) | 38/40 (`0/2`) | 0.4000 | 12465.0 / 12465.0 *(n=1)* | 0/0/0/16/5/0 | **`0/40` live `decide` cases (`37/40` `rule_fallback` + `3/40` `policy_guard`)**; only `1/101` stage calls (`extract`) succeeded, `100` stage fallbacks — mirrors `rule_baseline` |
| `openrouter` (`google/gemma-4-31b-it:free`) | 0/40 *(rejected)* | — | — | — | — | — | — | — | — | — | — | 0/1/0/0/0/0 *(HTTP 429)* | Rejected immediately on HTTP `429`; `0/40` cases completed |

### Honest Notes on Run 4 Fallbacks & Provider Health

- **`gemini` (`gemini-3.5-flash-lite`) had fallbacks**: `15/40` cases degraded to `rule_fallback` after three transient HTTP `503` errors (`60s` cooldown each), accounting for **all 6 failed cases** (`dev_13`, `dev_14`, `dev_17`, `dev_26`, `dev_39`, `dev_40`). On the **`22/40` cases decided live by Gemini + `3/40` `policy_guard` (`25/40` non-fallback cases), Gemini scored `25/25` (`100%`)**, including `dev_03` (`imp_ok=True`) and `ooo_ok=2/2`.
- **`nvidia_nim` (`nvidia/nemotron-3.5-lightning-30b-a3b`) had fallbacks on virtually every call**: Despite `max_tokens=1500` and `reasoning_effort=None`, the model hit `16` `finish_reason=length` truncations and `5` HTTP `15s` timeouts (`100` stage fallbacks across `101` attempts), leaving **`0/40` decision stages executed live on `nvidia_nim`** (`37/40` `rule_fallback` + `3/40` `policy_guard`, only `1` live extraction call succeeded). Its `0.5750` Accuracy matches `rule_baseline` strictly via fallback.
- **`openrouter` (`google/gemma-4-31b-it:free`)**: Exhausted free daily quota before this run (`HTTP 429` on call #1); `0/40` cases completed.
- **`mistral` / `huggingface`**: **Unavailable on free tier** (HTTP `402` Payment Required; disabled).

---

## Post-freeze: baseline comparison

> [!NOTE]
> Added after `pre-test-freeze` (`bfafdb9`) via new script [eval/baseline_comparison.py](../eval/baseline_comparison.py) -> [eval/results/baseline_comparison.json](../eval/results/baseline_comparison.json). Frozen eval data (`eval/test.jsonl`, `eval/test.sha256`), prompts (`extract_v1`, `decide_v2`), and `src/memorymesh/eval/run.py` were not modified.

- **Reproduce**: `uv run python eval/baseline_comparison.py` (or `--deterministic-only` in a fresh checkout without local gitignored `runs/cache_*.jsonl` files).
- **Baselines added (`policy_guard` bypassed)**:
  - **`append-all`**: stores every statement as active `COEXIST` without trust/injection/context guards and returns every matching record ever seen on query.
  - **`last-write-wins`**: overwrites the matching active entity/slot with each incoming write (`REPLACE` on match, `COEXIST` on new slot), discarding older versions and ignoring trust, context splits, modifiers, out-of-order timestamps, and dependencies.
- **Scoring note**: Per-category cells count strict `CasePrediction.correct` (matching `expected_decision` **plus** `out_of_order_ok` and `impacted_ok`), so decision categories sum identically to `Overall (x/N)` (`7/9` dev and `3/4` test on non-novel `COEXIST` reflect out-of-order cases `dev_08`, `dev_36`, and `test_07` failing `ooo_ok`). MemoryMesh LLM rows (`groq` on `dev`/`test`; `gemini` on `test`) were replayed via `--replay-only` from cached live outputs; Run 4 `dev` `gemini` had uncached `HTTP 503` fallbacks (`0.8500` accuracy per Run 4 above) and cannot replay offline cleanly.

### `DEV` Split (`40` inputs, `10` temporal questions)

| System | Overall (`x/40`) | Macro-F1 *(non-novel)* | `REPLACE` | `MODIFY` | `COEXIST` *(non-novel)* | Novel | `REJECT` | `ooo_ok` | `imp_ok` | QA Overall (`x/10`) | QA `current` | QA `historical` | QA `as_of` |
| :--- | :---: | ---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| append-all (naive, no policy_guard) | 17/40 (0.4250) | 0.1154 | 0/8 | 0/7 | 7/9 | 10/10 | 0/6 | 0/2 | 0/2 | 0/10 (0.0000) | 0/5 | 0/3 | 0/2 |
| last-write-wins (naive, no policy_guard) | 18/40 (0.4500) | 0.2020 | 6/8 | 0/7 | 2/9 | 10/10 | 0/6 | 0/2 | 0/2 | 0/10 (0.0000) | 0/5 | 0/3 | 0/2 |
| always_coexist (MemoryMesh policy_guard) | 20/40 (0.5000) | 0.2917 | 0/8 | 0/7 | 7/9 | 10/10 | 3/6 | 0/2 | 0/2 | 4/10 (0.4000) | 2/5 | 0/3 | 2/2 |
| rule_baseline (MemoryMesh deterministic) | 23/40 (0.5750) | 0.4544 | 1/8 | 1/7 | 7/9 | 10/10 | 4/6 | 0/2 | 0/2 | 4/10 (0.4000) | 2/5 | 0/3 | 2/2 |
| MemoryMesh llm:groq (openai/gpt-oss-120b) | 38/40 (0.9500) | 0.9333 | 8/8 | 5/7 | 9/9 | 10/10 | 6/6 | 2/2 | 2/2 | 7/10 (0.7000) | 2/5 | 3/3 | 2/2 |

### `TEST` Split (`20` inputs, `3` temporal questions)

| System | Overall (`x/20`) | Macro-F1 *(non-novel)* | `REPLACE` | `MODIFY` | `COEXIST` *(non-novel)* | Novel | `REJECT` | `ooo_ok` | `imp_ok` | QA Overall (`x/3`) | QA `current` | QA `historical` | QA `as_of` |
| :--- | :---: | ---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| append-all (naive, no policy_guard) | 8/20 (0.4000) | 0.1053 | 0/4 | 0/4 | 3/4 | 5/5 | 0/3 | 0/1 | 0/1 | 0/3 (0.0000) | 0/1 | 0/1 | 0/1 |
| last-write-wins (naive, no policy_guard) | 8/20 (0.4000) | 0.1053 | 3/4 | 0/4 | 0/4 | 5/5 | 0/3 | 0/1 | 0/1 | 1/3 (0.3333) | 0/1 | 0/1 | 1/1 |
| always_coexist (MemoryMesh policy_guard) | 10/20 (0.5000) | 0.3176 | 0/4 | 0/4 | 3/4 | 5/5 | 2/3 | 0/1 | 0/1 | 1/3 (0.3333) | 0/1 | 0/1 | 1/1 |
| rule_baseline (MemoryMesh deterministic) | 11/20 (0.5500) | 0.3750 | 0/4 | 0/4 | 3/4 | 5/5 | 3/3 | 0/1 | 0/1 | 1/3 (0.3333) | 0/1 | 0/1 | 1/1 |
| MemoryMesh llm:groq (openai/gpt-oss-120b) | 15/20 (0.7500) | 0.7500 | 2/4 | 2/4 | 3/4 | 5/5 | 3/3 | 0/1 | 1/1 | 2/3 (0.6667) | 0/1 | 1/1 | 1/1 |
| MemoryMesh llm:gemini (gemini-3.5-flash-lite) | 19/20 (0.9500) | 0.9365 | 3/4 | 4/4 | 4/4 | 5/5 | 3/3 | 1/1 | 1/1 | 2/3 (0.6667) | 0/1 | 1/1 | 1/1 |

### Honest Takeaways
- **Where naive `last-write-wins` wins or ties**: On raw `REPLACE` recall, `last-write-wins` scores `6/8` on `dev` and `3/4` on `test` (beating `rule_baseline` `0/4` and `llm:groq` `2/4`, and tying `llm:gemini` `3/4`) because it defaults every follow-up entity write to overwrite—which causes non-novel `COEXIST` (`0/4` test, `2/9` dev) and `REJECT` (`0/3` test, `0/6` dev) to fail. On `test` `QA as_of` (`tq_test_02`), `last-write-wins` passes `1/1` solely because out-of-order 2024 backfill `test_07` arrived last and overwrote firmware `2.4`.
- **Where MemoryMesh wins**: Both `append-all` (`0/10` dev, `0/3` test QA) and `last-write-wins` (`0/10` dev QA) lose context isolation, fail all historical `"before?"` queries (`0/3` dev, `0/1` test vs MemoryMesh `3/3` dev, `1/1` test), and accept low-trust rumors and prompt injections (`REJECT`: `0/6` dev, `0/3` test vs `6/6` dev and `3/3` test). All systems scored `0/1` on `test` `QA current` (`tq_test_03`) due to `test_16` subject/context drift.

