"""MemoryMesh FastAPI application with guardrails, rate limiting, and demo controls."""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from memorymesh.config import Settings, get_settings
from memorymesh.db.store import MemoryStore
from memorymesh.demo import (
    reset_demo_namespace,
    seed_demo_scenario,
    seed_showcase_scenario,
    validate_demo_namespace,
)
from memorymesh.engine.pipeline import MemoryPipeline
from memorymesh.engine.retrieval import MemoryRetriever
from memorymesh.llm.gateway import LLMGateway
from memorymesh.llm.replay import ReplayCacheMissError
from memorymesh.schemas import (
    DecisionsListResponse,
    DemoResetRequest,
    DemoSeedRequest,
    DemoSeedResponse,
    DemoShowcaseRequest,
    ErrorDetail,
    GraphResponse,
    IngestRequest,
    IngestResponse,
    MemoriesListResponse,
    MemoryStatus,
    NaiveComparisonResponse,
    QueryMode,
    QueryRequest,
    QueryResponse,
    StandardErrorResponse,
    TimelineResponse,
)

logger = logging.getLogger("memorymesh.api")

_NAMESPACE_PATTERN = r"^[a-zA-Z0-9_-]{1,64}$"
_REQUEST_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_DEFAULT_FRONTEND_DIR = Path(__file__).resolve().parents[3] / "frontend"
_JSON_POST_PATHS = frozenset({"/ingest", "/query", "/demo/seed", "/demo/showcase", "/demo/reset"})


class _PayloadTooLargeError(Exception):
    """Internal signal raised when streamed request body exceeds byte limit."""


class PerIpRateLimiter:
    """Thread-safe sliding-window (60s) rate limiter keyed by (bucket, client_ip)."""

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._window_seconds = window_seconds
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, str], deque[float]] = {}

    def check(self, *, bucket: str, client_ip: str, limit: int) -> tuple[bool, int]:
        """Record a hit if below limit; return `(allowed, retry_after_seconds)`."""
        now = self._clock()
        cutoff = now - self._window_seconds
        key = (bucket, client_ip)
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= cutoff:
                q.popleft()
            if limit <= 0 or len(q) >= limit:
                oldest = q[0] if q else now
                retry_after = max(1, math.ceil((oldest + self._window_seconds) - now))
                return False, retry_after
            q.append(now)
            return True, 0


def _error_payload(
    *,
    code: str,
    message: str,
    request_id: str,
    details: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return StandardErrorResponse(
        error=ErrorDetail(
            code=code,
            message=message,
            request_id=request_id,
            details=details or [],
        )
    ).model_dump()


def _status_to_code(status_code: int) -> str:
    mapping = {
        400: "bad_request",
        403: "forbidden",
        404: "not_found",
        413: "payload_too_large",
        422: "validation_error",
        429: "rate_limit_exceeded",
        503: "service_unavailable",
    }
    return mapping.get(status_code, "http_error" if status_code < 500 else "internal_error")


def _extract_request_id(request: Request) -> str:
    rid = getattr(request.state, "request_id", None)
    if isinstance(rid, str) and rid:
        return rid
    return f"req_{uuid.uuid4().hex[:12]}"


def _client_ip(request: Request) -> str:
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


class RequestGuardsMiddleware:
    """Enforce request IDs, strict body size limit, security headers, and safe 500s."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_req_id: str | None = None
        content_length_raw: str | None = None
        for k_bytes, v_bytes in scope.get("headers", []):
            key_lower = k_bytes.decode("latin-1").lower()
            if key_lower == "x-request-id":
                raw_req_id = v_bytes.decode("latin-1").strip()
            elif key_lower == "content-length":
                content_length_raw = v_bytes.decode("latin-1").strip()

        request_id = (
            raw_req_id
            if raw_req_id is not None and _REQUEST_ID_RE.match(raw_req_id)
            else f"req_{uuid.uuid4().hex[:12]}"
        )
        state = scope.setdefault("state", {})
        state["request_id"] = request_id

        response_started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "no-referrer"
            await send(message)

        if content_length_raw is not None:
            try:
                content_length = int(content_length_raw)
            except ValueError:
                resp = JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content=_error_payload(
                        code="invalid_content_length",
                        message="Invalid Content-Length header.",
                        request_id=request_id,
                    ),
                )
                await resp(scope, receive, send_with_headers)
                return
            if content_length > self.max_bytes:
                resp = JSONResponse(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    content=_error_payload(
                        code="payload_too_large",
                        message=f"Request body exceeds limit of {self.max_bytes} bytes.",
                        request_id=request_id,
                    ),
                )
                await resp(scope, receive, send_with_headers)
                return

        total_bytes = 0

        async def guarded_receive() -> Message:
            nonlocal total_bytes
            message = await receive()
            if message["type"] == "http.request":
                total_bytes += len(message.get("body", b""))
                if total_bytes > self.max_bytes:
                    raise _PayloadTooLargeError()
            return message

        active_receive = guarded_receive
        if scope.get("method") == "POST" and scope.get("path") in _JSON_POST_PATHS:
            chunks: list[bytes] = []
            try:
                while True:
                    msg = await guarded_receive()
                    if msg["type"] == "http.request":
                        chunk = msg.get("body", b"")
                        if chunk:
                            chunks.append(chunk)
                        if not msg.get("more_body", False):
                            break
                    elif msg["type"] == "http.disconnect":
                        break
            except _PayloadTooLargeError:
                resp = JSONResponse(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    content=_error_payload(
                        code="payload_too_large",
                        message=f"Request body exceeds limit of {self.max_bytes} bytes.",
                        request_id=request_id,
                    ),
                )
                await resp(scope, receive, send_with_headers)
                return

            raw_body = b"".join(chunks)
            if not raw_body.strip():
                resp = JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content=_error_payload(
                        code="bad_request",
                        message="Empty request body; expected a JSON object.",
                        request_id=request_id,
                    ),
                )
                await resp(scope, receive, send_with_headers)
                return

            try:
                decoded = raw_body.decode("utf-8")
                parsed_json = json.loads(decoded)
            except (UnicodeDecodeError, json.JSONDecodeError):
                resp = JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content=_error_payload(
                        code="bad_request",
                        message="Invalid JSON request body; expected a JSON object.",
                        request_id=request_id,
                    ),
                )
                await resp(scope, receive, send_with_headers)
                return

            if not isinstance(parsed_json, dict):
                resp = JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content=_error_payload(
                        code="bad_request",
                        message="Request JSON body must be a JSON object.",
                        request_id=request_id,
                    ),
                )
                await resp(scope, receive, send_with_headers)
                return

            sent_cached = False

            async def replay_receive() -> Message:
                nonlocal sent_cached
                if not sent_cached:
                    sent_cached = True
                    return {"type": "http.request", "body": raw_body, "more_body": False}
                return {"type": "http.disconnect"}

            active_receive = replay_receive

        try:
            await self.app(scope, active_receive, send_with_headers)
        except _PayloadTooLargeError:
            if not response_started:
                resp = JSONResponse(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    content=_error_payload(
                        code="payload_too_large",
                        message=f"Request body exceeds limit of {self.max_bytes} bytes.",
                        request_id=request_id,
                    ),
                )
                await resp(scope, receive, send_with_headers)
        except Exception:
            logger.exception("Unhandled error in request %s", request_id)
            if not response_started:
                resp = JSONResponse(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    content=_error_payload(
                        code="internal_error",
                        message="An internal server error occurred.",
                        request_id=request_id,
                    ),
                )
                await resp(scope, receive, send_with_headers)


class _AppRuntime:
    """Lazy runtime container holding SQLite store, gateway, pipeline, and retriever."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: MemoryStore | None,
        gateway: LLMGateway | None,
        clock: Callable[[], float] | None,
    ) -> None:
        self._settings = settings
        self._external_store = store
        self._owned_store: MemoryStore | None = None
        self._gateway = gateway
        self._clock = clock
        self._pipeline: MemoryPipeline | None = None
        self._retriever: MemoryRetriever | None = None
        self._lock = threading.Lock()

    def ensure_initialized(self) -> tuple[MemoryStore, LLMGateway, MemoryPipeline, MemoryRetriever]:
        """Initialize owned SQLite connection & pipeline once on startup or first use."""
        with self._lock:
            active_store = self._external_store or self._owned_store
            if active_store is None:
                self._owned_store = MemoryStore(self._settings.MEMORYMESH_DB_PATH)
                active_store = self._owned_store
            if self._gateway is None:
                self._gateway = LLMGateway(settings=self._settings, clock=self._clock)
            if self._pipeline is None:
                self._pipeline = MemoryPipeline(
                    active_store,
                    settings=self._settings,
                    gateway=self._gateway,
                )
            if self._retriever is None:
                self._retriever = MemoryRetriever(active_store)
            return active_store, self._gateway, self._pipeline, self._retriever

    def close(self) -> None:
        """Close internally owned SQLite connection on shutdown."""
        with self._lock:
            if self._owned_store is not None:
                self._owned_store.close()
                self._owned_store = None


def create_app(
    *,
    settings: Settings | None = None,
    store: MemoryStore | None = None,
    gateway: LLMGateway | None = None,
    clock: Callable[[], float] | None = None,
    recorded_demo_path: Path | None = None,
    frontend_dir: Path | None = None,
) -> FastAPI:
    """Build and configure the MemoryMesh FastAPI application."""
    resolved_settings = settings or get_settings()
    rate_limiter = PerIpRateLimiter(clock=clock)
    runtime = _AppRuntime(
        settings=resolved_settings,
        store=store,
        gateway=gateway,
        clock=clock,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        runtime.ensure_initialized()
        try:
            yield
        finally:
            runtime.close()

    docs_enabled = resolved_settings.MEMORYMESH_ENABLE_API_DOCS
    application = FastAPI(
        title="MemoryMesh API",
        version="0.1.0",
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
        lifespan=lifespan,
    )

    # Guardrails: strict body size limit, request IDs, and no-stacktrace error envelope.
    # CORS middleware is intentionally omitted (same-origin static serving only).
    application.add_middleware(
        RequestGuardsMiddleware,
        max_bytes=resolved_settings.MEMORYMESH_MAX_REQUEST_BYTES,
    )

    @application.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        safe_details = [
            {
                "loc": [str(part) for part in err.get("loc", ())],
                "msg": str(err.get("msg", "Invalid value")),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=_error_payload(
                code="validation_error",
                message="Request validation failed.",
                request_id=_extract_request_id(request),
                details=safe_details,
            ),
        )

    @application.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        headers = dict(exc.headers) if exc.headers else None
        return JSONResponse(
            status_code=exc.status_code,
            headers=headers,
            content=_error_payload(
                code=_status_to_code(exc.status_code),
                message=str(exc.detail),
                request_id=_extract_request_id(request),
            ),
        )

    @application.exception_handler(ValueError)
    async def handle_value_error(
        request: Request,
        exc: ValueError,
    ) -> JSONResponse:
        msg = (
            "Invalid or empty JSON payload." if isinstance(exc, json.JSONDecodeError) else str(exc)
        )
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=_error_payload(
                code="bad_request",
                message=msg,
                request_id=_extract_request_id(request),
            ),
        )

    @application.exception_handler(ReplayCacheMissError)
    async def handle_replay_cache_miss(
        request: Request,
        exc: ReplayCacheMissError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=_error_payload(
                code="replay_cache_miss",
                message=str(exc),
                request_id=_extract_request_id(request),
            ),
        )

    @application.exception_handler(Exception)
    async def handle_unexpected_error(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        rid = _extract_request_id(request)
        logger.exception("Unhandled route exception for request %s: %s", rid, type(exc).__name__)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=_error_payload(
                code="internal_error",
                message="An internal server error occurred.",
                request_id=rid,
            ),
        )

    def _enforce_rate_limit(request: Request, *, bucket: str, limit: int) -> JSONResponse | None:
        allowed, retry_after = rate_limiter.check(
            bucket=bucket,
            client_ip=_client_ip(request),
            limit=limit,
        )
        if allowed:
            return None
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(retry_after)},
            content=_error_payload(
                code="rate_limit_exceeded",
                message=(
                    f"Rate limit exceeded for /{bucket} "
                    f"({limit} requests/min). Retry after {retry_after}s."
                ),
                request_id=_extract_request_id(request),
            ),
        )

    @application.get("/health")
    def health_check() -> JSONResponse:
        active_store, active_gateway, _pipe, _ret = runtime.ensure_initialized()
        db_ok = active_store.ping()
        utc_day, used_calls, daily_cap = active_gateway.get_daily_usage()
        provider_statuses: list[dict[str, Any]] = []
        for cfg in resolved_settings.get_provider_registry():
            key_present = resolved_settings.get_secret_value(cfg.api_key_env_var) is not None
            model_set = bool(cfg.model.strip())
            if (
                cfg.retired
                or not cfg.enabled
                or not cfg.in_failover_chain
                or not key_present
                or not model_set
            ):
                p_status = "disabled"
            elif active_gateway.is_in_cooldown(cfg.name):
                p_status = "cooldown"
            else:
                p_status = "ready"
            provider_statuses.append(
                {
                    "name": cfg.name,
                    "priority": cfg.priority,
                    "enabled": cfg.enabled,
                    "in_failover_chain": cfg.in_failover_chain,
                    "configured": key_present and model_set,
                    "model": cfg.model or "unset",
                    "status": p_status,
                }
            )
        http_code = status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(
            status_code=http_code,
            content={
                "status": "ok" if db_ok else "degraded",
                "db": "ok" if db_ok else "error",
                "environment": resolved_settings.MEMORYMESH_ENV,
                "demo_endpoints_enabled": resolved_settings.MEMORYMESH_ENABLE_DEMO_ENDPOINTS,
                "api_docs_enabled": resolved_settings.MEMORYMESH_ENABLE_API_DOCS,
                "replay_mode": resolved_settings.MEMORYMESH_REPLAY,
                "record_mode": resolved_settings.MEMORYMESH_RECORD,
                "daily_llm_usage": {
                    "utc_day": utc_day,
                    "calls_used": used_calls,
                    "daily_cap": daily_cap,
                },
                "providers": provider_statuses,
            },
        )

    @application.post("/ingest", response_model=IngestResponse)
    def ingest_memory(request: Request, payload: IngestRequest) -> IngestResponse | JSONResponse:
        limited = _enforce_rate_limit(
            request,
            bucket="ingest",
            limit=resolved_settings.MEMORYMESH_RATE_LIMIT_INGEST_PER_MIN,
        )
        if limited is not None:
            return limited
        _store, _gw, active_pipeline, _ret = runtime.ensure_initialized()
        # Free-text ingest always runs live through LLMGateway -> policy -> rule_fallback.
        return active_pipeline.ingest(payload)

    @application.post("/query", response_model=QueryResponse)
    def query_memories(request: Request, payload: QueryRequest) -> QueryResponse | JSONResponse:
        limited = _enforce_rate_limit(
            request,
            bucket="query",
            limit=resolved_settings.MEMORYMESH_RATE_LIMIT_QUERY_PER_MIN,
        )
        if limited is not None:
            return limited
        _store, _gw, _pipe, active_retriever = runtime.ensure_initialized()
        return active_retriever.query(payload, auto_temporal=payload.auto_temporal)

    @application.get("/memories", response_model=MemoriesListResponse)
    def list_memories(
        namespace: Annotated[str, Query(pattern=_NAMESPACE_PATTERN)] = "default",
        mem_status: Annotated[MemoryStatus | None, Query(alias="status")] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> MemoriesListResponse:
        active_store, _gw, _pipe, _ret = runtime.ensure_initialized()
        items = active_store.list_memories(namespace=namespace, status=mem_status, limit=limit)
        return MemoriesListResponse(namespace=namespace, count=len(items), memories=items)

    @application.get("/graph", response_model=GraphResponse)
    def get_graph(
        namespace: Annotated[str, Query(pattern=_NAMESPACE_PATTERN)] = "default",
    ) -> GraphResponse:
        active_store, _gw, _pipe, _ret = runtime.ensure_initialized()
        nodes, edges = active_store.get_graph(namespace=namespace)
        sources = active_store.get_sources_by_ids([n.source_id for n in nodes])
        impacted_ids = active_store.get_all_impacted_dependent_ids(namespace=namespace)
        return GraphResponse(
            namespace=namespace,
            nodes=nodes,
            edges=edges,
            sources=sources,
            impacted_memory_ids=impacted_ids,
        )

    @application.get("/timeline", response_model=TimelineResponse)
    def get_timeline(
        namespace: Annotated[str, Query(pattern=_NAMESPACE_PATTERN)] = "default",
        as_of: Annotated[str | None, Query(max_length=120)] = None,
    ) -> TimelineResponse:
        _store, _gw, _pipe, active_retriever = runtime.ensure_initialized()
        return active_retriever.get_timeline(namespace=namespace, as_of=as_of)

    @application.get("/decisions", response_model=DecisionsListResponse)
    def list_decisions(
        namespace: Annotated[str, Query(pattern=_NAMESPACE_PATTERN)] = "default",
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> DecisionsListResponse:
        active_store, _gw, _pipe, _ret = runtime.ensure_initialized()
        items = active_store.list_decisions(namespace=namespace, limit=limit)
        return DecisionsListResponse(namespace=namespace, count=len(items), decisions=items)

    @application.get("/compare/naive", response_model=NaiveComparisonResponse)
    def compare_naive(
        query: Annotated[str, Query(min_length=1, max_length=1000)],
        namespace: Annotated[str, Query(pattern=_NAMESPACE_PATTERN)] = "default",
        mode: Annotated[QueryMode, Query()] = "current",
        as_of: Annotated[str | None, Query(max_length=120)] = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
        auto_temporal: Annotated[bool, Query()] = False,
        context: Annotated[str | None, Query(max_length=500)] = None,
    ) -> NaiveComparisonResponse:
        context_tags: dict[str, str] | None = None
        if context is not None and context.strip():
            try:
                parsed_ctx = json.loads(context)
            except json.JSONDecodeError as exc:
                raise ValueError("Invalid context JSON query parameter.") from exc
            if not isinstance(parsed_ctx, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in parsed_ctx.items()
            ):
                raise ValueError("Context JSON query parameter must be a string map.")
            context_tags = parsed_ctx
        _store, _gw, _pipe, active_retriever = runtime.ensure_initialized()
        return active_retriever.compare_naive(
            query=query,
            namespace=namespace,
            mode=mode,
            as_of=as_of,
            context_tags=context_tags,
            limit=limit,
            auto_temporal=auto_temporal,
        )

    def _require_demo_enabled(request: Request) -> JSONResponse | None:
        if resolved_settings.MEMORYMESH_ENABLE_DEMO_ENDPOINTS:
            return None
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content=_error_payload(
                code="demo_endpoints_disabled",
                message=(
                    "Demo endpoints are disabled. Set MEMORYMESH_ENABLE_DEMO_ENDPOINTS=true "
                    "to enable /demo/seed, /demo/showcase, and /demo/reset."
                ),
                request_id=_extract_request_id(request),
            ),
        )

    @application.post("/demo/seed", response_model=DemoSeedResponse)
    def demo_seed(
        request: Request,
        payload: DemoSeedRequest | None = None,
    ) -> DemoSeedResponse | JSONResponse:
        disabled = _require_demo_enabled(request)
        if disabled is not None:
            return disabled
        req_body = payload or DemoSeedRequest()
        validate_demo_namespace(req_body.namespace)
        active_store, active_gateway, _pipe, _ret = runtime.ensure_initialized()
        return seed_demo_scenario(
            store=active_store,
            settings=resolved_settings,
            gateway=active_gateway,
            namespace=req_body.namespace,
            use_recorded=False if resolved_settings.MEMORYMESH_REPLAY else req_body.use_recorded,
            reset=req_body.reset,
            recorded_path=recorded_demo_path,
        )

    @application.post("/demo/showcase", response_model=DemoSeedResponse)
    def demo_showcase(
        request: Request,
        payload: DemoShowcaseRequest | None = None,
    ) -> DemoSeedResponse | JSONResponse:
        disabled = _require_demo_enabled(request)
        if disabled is not None:
            return disabled
        req_body = payload or DemoShowcaseRequest()
        validate_demo_namespace(req_body.namespace)
        active_store, _gw, _pipe, _ret = runtime.ensure_initialized()
        return seed_showcase_scenario(
            store=active_store,
            settings=resolved_settings,
            namespace=req_body.namespace,
            reset=req_body.reset,
        )

    @application.post("/demo/reset")
    def demo_reset(
        request: Request,
        payload: DemoResetRequest | None = None,
    ) -> JSONResponse:
        disabled = _require_demo_enabled(request)
        if disabled is not None:
            return disabled
        req_body = payload or DemoResetRequest()
        validate_demo_namespace(req_body.namespace)
        active_store, _gw, _pipe, _ret = runtime.ensure_initialized()
        deleted = reset_demo_namespace(store=active_store, namespace=req_body.namespace)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"namespace": req_body.namespace, "deleted": deleted},
        )

    static_dir = frontend_dir or _DEFAULT_FRONTEND_DIR
    if static_dir.is_dir() and (static_dir / "index.html").is_file():
        application.mount("/", StaticFiles(directory=str(static_dir), html=True), name="frontend")

    return application


app = create_app()
