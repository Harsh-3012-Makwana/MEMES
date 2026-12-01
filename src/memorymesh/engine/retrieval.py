"""Temporal, context-aware, and side-by-side naive retrieval engine."""

from __future__ import annotations

import re

from memorymesh.db.store import MemoryStore
from memorymesh.normalize import normalize_context_tags, parse_timestamp
from memorymesh.schemas import (
    NaiveComparisonResponse,
    QueryMode,
    QueryRequest,
    QueryResponse,
    TimelineResponse,
)

_HISTORICAL_QUERY_RE = re.compile(
    r"\b(?:before|previously|earlier|used\s+to|former|prior|past|history|originally)\b",
    re.I,
)
_CURRENT_QUERY_RE = re.compile(
    r"\b(?:currently|now|today|latest|present)\b",
    re.I,
)
_AS_OF_QUERY_RE = re.compile(
    r"\b(?:as\s+of|on|in|during)\s+"
    r"(\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}Z?)?|\d{4}[-/]\d{1,2}|"
    r"(?:jan|january|feb|february|mar|march|apr|april|may|jun|june|jul|july|"
    r"aug|august|sep|sept|september|oct|october|nov|november|dec|december)"
    r"(?:\s+\d{1,2},?)?\s+\d{4}|\d{4})\b",
    re.I,
)


def infer_temporal_intent(query_text: str) -> tuple[QueryMode, str | None]:
    """Infer temporal mode and optional `as_of` date from natural-language questions."""
    if match := _AS_OF_QUERY_RE.search(query_text):
        parsed, precision = parse_timestamp(match.group(1))
        if parsed is not None and precision != "missing":
            return "as_of", parsed

    if _HISTORICAL_QUERY_RE.search(query_text):
        return "historical", None

    if _CURRENT_QUERY_RE.search(query_text):
        return "current", None

    return "current", None


class MemoryRetriever:
    """High-level query, timeline, and naive comparator interface."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    def query(self, request: QueryRequest, *, auto_temporal: bool = False) -> QueryResponse:
        """Run temporal + context-scoped retrieval against MemoryStore."""
        mode = request.mode
        raw_as_of = request.as_of

        if auto_temporal and request.as_of is None:
            inferred_mode, inferred_as_of = infer_temporal_intent(request.query)
            mode = inferred_mode
            raw_as_of = inferred_as_of

        normalized_as_of: str | None = None
        if raw_as_of is not None:
            parsed, precision = parse_timestamp(raw_as_of)
            if parsed is None or precision == "missing":
                raise ValueError(f"Invalid as_of timestamp: '{raw_as_of}'")
            normalized_as_of = parsed
            if mode != "as_of" and request.as_of is not None:
                mode = "as_of"

        norm_ctx = normalize_context_tags(request.context_tags)
        results = self.store.query_memories(
            namespace=request.namespace,
            query_text=request.query,
            mode=mode,
            as_of=normalized_as_of,
            context_tags=norm_ctx,
            limit=request.limit,
        )
        return QueryResponse(
            query=request.query,
            namespace=request.namespace,
            mode=mode,
            as_of=normalized_as_of,
            context_tags=norm_ctx,
            results=results,
        )

    def ask(
        self,
        question: str,
        *,
        namespace: str = "default",
        context_tags: dict[str, str] | None = None,
        limit: int = 10,
    ) -> QueryResponse:
        """Natural-language question helper that infers current/historical/as_of intent."""
        req = QueryRequest(
            query=question,
            namespace=namespace,
            mode="current",
            as_of=None,
            context_tags=context_tags or {},
            limit=limit,
        )
        return self.query(req, auto_temporal=True)

    def get_timeline(
        self, *, namespace: str = "default", as_of: str | None = None
    ) -> TimelineResponse:
        """Return active memories at `as_of` plus decision events for the time-travel slider."""
        normalized_as_of: str | None = None
        if as_of is not None and as_of.strip():
            parsed, precision = parse_timestamp(as_of)
            if parsed is None or precision == "missing":
                raise ValueError(f"Invalid timeline as_of timestamp: '{as_of}'")
            normalized_as_of = parsed
        return self.store.get_timeline(namespace=namespace, as_of=normalized_as_of)

    def compare_naive(
        self,
        *,
        query: str,
        namespace: str = "default",
        mode: QueryMode = "current",
        as_of: str | None = None,
        context_tags: dict[str, str] | None = None,
        limit: int = 10,
        auto_temporal: bool = False,
    ) -> NaiveComparisonResponse:
        """Compare MemoryMesh conflict-aware retrieval side-by-side against naive append-only."""
        mm_resp = self.query(
            QueryRequest(
                query=query,
                namespace=namespace,
                mode=mode,
                as_of=as_of,
                context_tags=context_tags or {},
                limit=limit,
            ),
            auto_temporal=auto_temporal,
        )
        naive_rows = self.store.search_naive_memories(
            namespace=namespace,
            query=query,
            limit=limit,
        )
        return NaiveComparisonResponse(
            query=query,
            namespace=namespace,
            as_of=mm_resp.as_of,
            memorymesh_results=mm_resp.results,
            naive_results=naive_rows,
        )
