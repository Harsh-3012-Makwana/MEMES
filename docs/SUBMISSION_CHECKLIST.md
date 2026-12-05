# Hackathon Submission Checklist

Use this checklist before finalizing your submission. Manual actions that require your browser, Render dashboard, video recorder, or hackathon portal are left unchecked (`[ ]`).

---

## Manual Pre-Submission Items (`TODO`)

- [ ] **GitHub repository public & clean**: Make the repository public on GitHub and push `main` plus tags (`pre-test-freeze`, `post-test-conflicts`). Confirm local uncommitted experiments are either intentionally committed or excluded before pushing.
- [ ] **README screenshot & final review**: Run the app in replay mode (`http://127.0.0.1:8000/#/graph`), capture a screenshot of the conflict timeline + `as_of` slider, and replace the `[Screenshot Placeholder]` in [README.md](../README.md).
- [ ] **Live hosted demo link**: Deploy to Render Free Tier following [DEPLOY.md](../DEPLOY.md), verify `GET https://<your-render-url>/health` returns `"replay_mode": true`, verify the header **`Replay mode`** pill renders, test **Run 7-Step Conflict Demo**, and add the live URL to your README/submission form (`TODO: <live-demo-url>`).
- [ ] **Demo video recorded & linked**: Record a short walkthrough showing Naive Append-Only vs. MemoryMesh (`REPLACE`, `COEXIST`, `REJECT`, `as_of` time-travel), upload it, and paste the link (`TODO: <demo-video-url>`).
- [ ] **`AI_USAGE.md` completed**: Fill in every `TODO` in [AI_USAGE.md](../AI_USAGE.md) (especially specific coding assistant models used and `"What I decided myself"`).
- [ ] **Submission portal & deadline**: Submit all required links before **`TODO: <submission-deadline-date-time> <time-zone>`**.

---

## Automated Repo Hygiene & Quality Gates (Verified Locally)

- [x] **Full git history secret scan (`19` commits scanned)**: Zero real API keys or private keys committed (`1` benign unit-test stub `gsk_test_unused` in `tests/integration/test_showcase.py`).
- [x] **`.gitignore` & `.env.example` audit**: `.gitignore` excludes `.env`, `.env.*` (`!.env.example`), `*.db*`, `*.sqlite*`, and `runs/`; `git ls-files` confirms `.env` and `*.db` are untracked; all key variables in `.env.example` are blank.
- [x] **MIT `LICENSE` added**: [LICENSE](../LICENSE) present at repository root.
- [x] **Frozen evaluation integrity**: `eval/test.jsonl` SHA-256 matches `eval/test.sha256` (`6213fbf27229c9477a5f9f328df96b267d7e6312cdf6ff73a8d83582615d583c`); `extract_v1`, `decide_v2`, and `eval/run.py` untouched post-freeze.
- [x] **Zero-key replay & free deployment ready**: [fixtures/llm_replay/demo_fixtures.json](../fixtures/llm_replay/demo_fixtures.json) (`11` live-recorded entries) passes keylessly; [Dockerfile](../Dockerfile) & [render.yaml](../render.yaml) default to `MEMORYMESH_REPLAY=true` and `demo*` namespace gating.
- [x] **Lint, formatting & tests**: `uv run ruff check .`, `uv run ruff format --check .`, and `uv run python -m pytest -v` pass cleanly after changes.
- [ ] **Static typecheck (`mypy src`) in non-blocked environment**: Blocked on this Windows host by Application Control `.pyd` DLL policy (`ImportError: DLL load failed while importing internal`); re-run `uv run python -m mypy src` in CI or a Linux container if full `mypy` sign-off is required.
