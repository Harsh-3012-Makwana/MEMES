# Experiments Log — MemoryMesh

> **Honesty Rule**: Only **measured** outputs from `uv run python -m memorymesh.eval.run` are recorded below. No estimates or unverified provider numbers appear in results tables.  
> **Eval Hygiene**: `eval/test.jsonl` (SHA-256 locked in `eval/test.sha256`) is untouched during development; all runs below use `eval/dev.jsonl` (40 cases, 20 distractor memories seeded per sequence). Note: all cases currently carry `verified=false` pending explicit user confirmation of the final approved ID list.

---

## Run 1 — Day 1 & Day 2 Non-LLM Baselines (`eval/dev.jsonl`)

- **Date**: 2026-12-01
- **Split**: `dev` (40 cases, 6 sequences, 20 background distractors seeded per sequence)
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

## Run 2 — Per-Provider LLM Evaluation (`eval/dev.jsonl`, `extract_v1` + `decide_v1`)

- **Status**: **Pending live API keys & verified models in `.env`.**
- **Skipped Providers (as of 2026-12-01 check)**: All 8 candidate providers (`gemini`, `groq`, `cerebras`, `nvidia_nim`, `openrouter`, `mistral`, `huggingface`, `github_models`) reported `enabled=False`, `key=absent`, `model=unset`.
- **Next Command (once `.env` is configured and verified via `verify_providers`)**:
  ```powershell
  uv run python -m memorymesh.eval.run --split dev --engine llm --sleep-seconds 1.5
  ```
