# Post-freeze production/demo container defaulting to keyless LLM replay mode
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MEMORYMESH_ENV=production \
    MEMORYMESH_REPLAY=true \
    MEMORYMESH_RECORD=false \
    MEMORYMESH_REPLAY_FIXTURES_PATH=/app/fixtures/llm_replay/demo_fixtures.json \
    MEMORYMESH_ENABLE_DEMO_ENDPOINTS=true \
    MEMORYMESH_ENABLE_API_DOCS=false \
    MEMORYMESH_DB_PATH=/app/data/memorymesh.db \
    PORT=8000

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY prompts ./prompts
COPY frontend ./frontend
COPY fixtures ./fixtures

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir uv \
    && uv sync --frozen --no-dev \
    && useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app/data /app/runs \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import os, urllib.request; port = os.environ.get('PORT', '8000'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3)"]

CMD ["sh", "-c", "exec /app/.venv/bin/uvicorn memorymesh.api.app:app --host 0.0.0.0 --port ${PORT:-8000}"]
