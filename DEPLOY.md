# Deploying MemoryMesh on Render (Free Tier)

This guide deploys MemoryMesh using the **Render Free Tier** ([`render.yaml`](render.yaml) and [`Dockerfile`](Dockerfile)).
The deployed service defaults to **replay mode (`MEMORYMESH_REPLAY=true`)** backed by the committed live-recorded fixtures in [`fixtures/llm_replay/demo_fixtures.json`](fixtures/llm_replay/demo_fixtures.json), so it runs with **zero LLM API keys**, **zero external network calls**, and **\$0 hosting cost**.

> [!NOTE]
> Live deployment could not be executed from this workspace environment because `docker` is not installed locally and no Render account credentials exist on this machine. Follow the manual steps below after pushing this repository to GitHub.

---

## Container Defaults & Guardrails

| Setting | Deployed Default | Why |
| :--- | :--- | :--- |
| `MEMORYMESH_REPLAY` | `true` | Serves cached real LLM responses keyed by `(stage, prompt_version, canonical_input)` hash (`4xx`/`503 replay_cache_miss` on uncached statements, no silent fallback). |
| `MEMORYMESH_RECORD` | `false` | Recording disabled in production/demo containers. |
| `MEMORYMESH_ENABLE_DEMO_ENDPOINTS` | `true` | Enables **Run 7-Step Conflict Demo**, **Scripted Showcase**, and **Reset** for interactive visitors while keeping namespace access strictly locked to `demo*` prefixes via `validate_demo_namespace`. |
| `MEMORYMESH_DB_PATH` | `/app/data/memorymesh.db` | Ephemeral container SQLite (`WAL` mode + `FTS5`). |
| Health check | `GET /health` | Verified by both Docker `HEALTHCHECK` and Render `healthCheckPath: /health`; returns `{"status": "ok", "replay_mode": true, ...}` so the UI header displays the `Replay mode` badge. |

Render's free web service spins down after periods of inactivity (~30–60s cold start on the next request) and resets `/app/data/memorymesh.db` on restart or redeploy. Visitors can re-seed the 7-step demo in one click.

---

## Step 1: Test Replay Mode Locally Before Pushing (PowerShell)

Verify the exact deployment settings locally without any API keys:

```powershell
$env:MEMORYMESH_ENV = "production"
$env:MEMORYMESH_REPLAY = "true"
$env:MEMORYMESH_RECORD = "false"
$env:MEMORYMESH_ENABLE_DEMO_ENDPOINTS = "true"
$env:MEMORYMESH_REPLAY_FIXTURES_PATH = "fixtures/llm_replay/demo_fixtures.json"
uv run uvicorn memorymesh.api.app:app --host 127.0.0.1 --port 8000
```

Then confirm:
1. Open `http://127.0.0.1:8000/` and check that the header shows `API: ok (DB: ok)` and the green **`Replay mode`** pill.
2. Call `GET http://127.0.0.1:8000/health` and confirm `"replay_mode": true`.
3. Click **Run 7-Step Conflict Demo** (calls `POST /demo/seed` on `namespace="demo"`), or call `POST /demo/showcase`.
4. Confirm `POST /demo/seed` with `{"namespace": "production"}` fails cleanly with HTTP `400` (`bad_request`, namespace lock to `demo*`).

Bash equivalent (Linux/macOS):

```bash
MEMORYMESH_ENV=production \
MEMORYMESH_REPLAY=true \
MEMORYMESH_RECORD=false \
MEMORYMESH_ENABLE_DEMO_ENDPOINTS=true \
MEMORYMESH_REPLAY_FIXTURES_PATH=fixtures/llm_replay/demo_fixtures.json \
uv run uvicorn memorymesh.api.app:app --host 127.0.0.1 --port 8000
```

---

## Step 2: Deploy to Render Free Tier (Blueprint)

1. Push this repository (including `Dockerfile`, `.dockerignore`, `render.yaml`, and `fixtures/llm_replay/demo_fixtures.json`) to your public or connected GitHub repository. Make sure `.env` and `*.db` remain untracked (`.gitignore` excludes both).
2. Sign in to [Render](https://render.com) -> **New +** -> **Blueprint**.
3. Connect your GitHub repository and select the branch to deploy.
4. Render automatically reads `render.yaml`:
   - Service type: **Web Service** (`runtime: docker`, `plan: free`)
   - Health Check Path: `/health`
   - Environment variables: `MEMORYMESH_REPLAY=true`, `MEMORYMESH_ENABLE_DEMO_ENDPOINTS=true` (no LLM API keys needed).
5. Click **Apply** / **Create New Resources** and wait for the Docker image build to finish.

### Alternative: Manual Web Service (Without Blueprint)

If creating a Web Service manually in the Render dashboard instead of a Blueprint:
- **Runtime**: `Docker`
- **Instance Type**: `Free`
- **Health Check Path**: `/health`
- **Environment Variables**: use the values listed in the table above (all defaults also live in `Dockerfile` `ENV` directives).

---

## Step 3: Post-Deploy Verification

Replace `<your-render-url>` with your assigned `https://*.onrender.com` URL:

1. `curl -sS https://<your-render-url>/health` -> verify `"status": "ok"` and `"replay_mode": true`.
2. Open `https://<your-render-url>/` in a browser -> verify the header **`Replay mode`** badge is visible.
3. Click **Run 7-Step Conflict Demo** -> confirm all 7 conflict resolution steps populate the graph and timeline.
4. *(Optional live mode)* If you later want free-text ingest of arbitrary unseen statements on a private deployment, set `MEMORYMESH_REPLAY=false`, add a single provider key (e.g., `GEMINI_API_KEY` + `GEMINI_ENABLED=true` + `GEMINI_MODEL=...`), and consider setting `MEMORYMESH_ENABLE_DEMO_ENDPOINTS=false` if hosting private data.
