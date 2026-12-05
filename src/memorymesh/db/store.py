"""Transactional SQLite repository for MemoryMesh memories, graph edges, and provenance."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any, Concatenate, cast

from memorymesh.normalize import (
    build_fts_match_query,
    context_relation,
    expand_predicate_search_tokens,
    is_valid_at,
    normalize_context_tags,
    parse_utc_datetime,
    tokenize_for_fts,
    utc_now_iso,
)
from memorymesh.schemas import (
    DatePrecision,
    DecisionEventRecord,
    IngestResponse,
    MemoryEdgeRecord,
    MemoryRecord,
    MemoryStatus,
    NaiveMemoryRecord,
    QueryMode,
    QueryResultItem,
    RelationType,
    SourceInput,
    SourceRecord,
    SourceType,
    TimelineResponse,
)

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def _synchronized[**P, R](
    fn: Callable[Concatenate[MemoryStore, P], R],
) -> Callable[Concatenate[MemoryStore, P], R]:
    """Serialize SQLite access per MemoryStore instance across FastAPI worker threads."""

    @wraps(fn)
    def wrapper(self: MemoryStore, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._lock:
            return fn(self, *args, **kwargs)

    return wrapper


@dataclass(frozen=True)
class MemoryIntervalUpdate:
    """Deterministic update closing or transitioning an existing memory row."""

    memory_id: str
    new_status: MemoryStatus
    valid_to: str | None
    updated_at: str


@dataclass(frozen=True)
class PendingEdge:
    """Edge specification materialized atomically once new memory ID exists."""

    from_memory_id: str
    to_memory_id: str
    relation_type: RelationType
    reason: str
    confidence: float


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _context_tags_to_fts_text(context_tags: dict[str, str]) -> str:
    return " ".join(f"{k} {v}" for k, v in sorted(context_tags.items()))


class MemoryStore:
    """Single-database ACID storage engine backed by SQLite + FTS5."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    @_synchronized
    def _init_schema(self) -> None:
        self._conn.execute("PRAGMA foreign_keys = ON;")
        schema_sql = _SCHEMA_PATH.read_text(encoding="utf-8")
        self._conn.executescript(schema_sql)
        cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(decision_events)").fetchall()
        }
        if "conflicting_memory_ids_json" not in cols:
            self._conn.execute(
                "ALTER TABLE decision_events "
                "ADD COLUMN conflicting_memory_ids_json TEXT NOT NULL DEFAULT '[]'"
            )
        if "conflict_reason" not in cols:
            self._conn.execute("ALTER TABLE decision_events ADD COLUMN conflict_reason TEXT")
        self._conn.execute("PRAGMA foreign_keys = ON;")

    @_synchronized
    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                self._conn.rollback()
                raise
            else:
                self._conn.commit()

    @staticmethod
    def _row_to_source(row: sqlite3.Row) -> SourceRecord:
        return SourceRecord(
            id=str(row["id"]),
            name=str(row["name"]),
            source_type=cast(SourceType, row["source_type"]),
            trust_score=float(row["trust_score"]),
            metadata=cast(dict[str, Any], json.loads(str(row["metadata_json"]))),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_memory(row: sqlite3.Row) -> MemoryRecord:
        return MemoryRecord(
            id=str(row["id"]),
            namespace=str(row["namespace"]),
            raw_text=str(row["raw_text"]),
            normalized_claim=str(row["normalized_claim"]),
            subject_key=str(row["subject_key"]),
            predicate_key=str(row["predicate_key"]),
            object_value=str(row["object_value"]),
            context_tags=cast(dict[str, str], json.loads(str(row["context_tags_json"]))),
            valid_from=str(row["valid_from"]) if row["valid_from"] is not None else None,
            valid_to=str(row["valid_to"]) if row["valid_to"] is not None else None,
            date_precision=cast(DatePrecision, row["date_precision"]),
            ingested_at=str(row["ingested_at"]),
            status=cast(MemoryStatus, row["status"]),
            confidence=float(row["confidence"]),
            source_id=str(row["source_id"]),
            root_memory_id=(
                str(row["root_memory_id"]) if row["root_memory_id"] is not None else None
            ),
            extraction_engine=str(row["extraction_engine"]),
            extraction_provider=str(row["extraction_provider"]),
            model_version=str(row["model_version"]),
            prompt_version=str(row["prompt_version"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_edge(row: sqlite3.Row) -> MemoryEdgeRecord:
        return MemoryEdgeRecord(
            id=str(row["id"]),
            namespace=str(row["namespace"]),
            from_memory_id=str(row["from_memory_id"]),
            to_memory_id=str(row["to_memory_id"]),
            relation_type=cast(RelationType, row["relation_type"]),
            reason=str(row["reason"]),
            confidence=float(row["confidence"]),
            decision_event_id=str(row["decision_event_id"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> DecisionEventRecord:
        return DecisionEventRecord(
            id=str(row["id"]),
            namespace=str(row["namespace"]),
            input_text=str(row["input_text"]),
            source_id=str(row["source_id"]),
            candidate_ids=cast(list[str], json.loads(str(row["candidate_ids_json"]))),
            is_novel=bool(row["is_novel"]),
            decision=row["decision"],
            resulting_memory_id=(
                str(row["resulting_memory_id"]) if row["resulting_memory_id"] is not None else None
            ),
            reason=str(row["reason"]),
            conflicting_memory_ids=cast(
                list[str], json.loads(str(row["conflicting_memory_ids_json"] or "[]"))
            ),
            conflict_reason=(
                str(row["conflict_reason"]) if row["conflict_reason"] is not None else None
            ),
            decision_engine=row["decision_engine"],
            provider=str(row["provider"]),
            model_version=str(row["model_version"]),
            prompt_version=str(row["prompt_version"]),
            latency_ms=int(row["latency_ms"]),
            token_usage=cast(dict[str, Any], json.loads(str(row["token_usage_json"]))),
            validation_status=str(row["validation_status"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_naive(row: sqlite3.Row) -> NaiveMemoryRecord:
        return NaiveMemoryRecord(
            id=str(row["id"]),
            namespace=str(row["namespace"]),
            raw_text=str(row["raw_text"]),
            source_id=str(row["source_id"]),
            ingested_at=str(row["ingested_at"]),
        )

    @_synchronized
    def ensure_source(self, source: SourceInput, *, created_at: str | None = None) -> SourceRecord:
        """Create or reuse an identical provenance source entry."""
        metadata_json = json.dumps(source.metadata, sort_keys=True)
        existing = self._conn.execute(
            """
            SELECT * FROM sources
            WHERE name = ? AND source_type = ? AND ABS(trust_score - ?) < 1e-9
              AND metadata_json = ?
            LIMIT 1
            """,
            (source.name, source.source_type, source.trust_score, metadata_json),
        ).fetchone()
        if existing is not None:
            return self._row_to_source(existing)

        source_id = _new_id("src")
        ts = created_at or utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO sources (id, name, source_type, trust_score, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (source_id, source.name, source.source_type, source.trust_score, metadata_json, ts),
            )
        row = self._conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        assert row is not None
        return self._row_to_source(row)

    @_synchronized
    def append_naive_memory(
        self,
        *,
        namespace: str,
        raw_text: str,
        source_id: str,
        ingested_at: str | None = None,
    ) -> NaiveMemoryRecord:
        """Append raw statement to naive baseline table for side-by-side demo comparison."""
        naive_id = _new_id("naive")
        ts = ingested_at or utc_now_iso()
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO naive_memories (id, namespace, raw_text, source_id, ingested_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (naive_id, namespace, raw_text, source_id, ts),
            )
        return NaiveMemoryRecord(
            id=naive_id,
            namespace=namespace,
            raw_text=raw_text,
            source_id=source_id,
            ingested_at=ts,
        )

    @_synchronized
    def ping(self) -> bool:
        """Verify SQLite connectivity with a lightweight read."""
        row = self._conn.execute("SELECT 1").fetchone()
        return row is not None

    @_synchronized
    def search_naive_memories(
        self,
        *,
        namespace: str,
        query: str,
        limit: int = 20,
    ) -> list[NaiveMemoryRecord]:
        """Search append-only naive memories by keyword overlap and recency."""
        rows = self._conn.execute(
            """
            SELECT * FROM naive_memories
            WHERE namespace = ?
            ORDER BY ingested_at DESC, rowid DESC
            """,
            (namespace,),
        ).fetchall()
        query_tokens = set(tokenize_for_fts(query))
        if not query_tokens:
            return [self._row_to_naive(r) for r in rows[:limit]]

        scored: list[tuple[int, int, NaiveMemoryRecord]] = []
        for idx, row in enumerate(rows):
            row_tokens = set(tokenize_for_fts(str(row["raw_text"])))
            overlap = len(query_tokens.intersection(row_tokens))
            if overlap > 0:
                scored.append((overlap, -idx, self._row_to_naive(row)))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored[:limit]]

    @_synchronized
    def get_source_trusts(self, source_ids: list[str]) -> dict[str, float]:
        """Return mapping of source_id -> trust_score for policy trust checks."""
        if not source_ids:
            return {}
        unique_ids = list(dict.fromkeys(source_ids))
        placeholders = ",".join("?" for _ in unique_ids)
        rows = self._conn.execute(
            f"SELECT id, trust_score FROM sources WHERE id IN ({placeholders})",
            unique_ids,
        ).fetchall()
        return {str(row["id"]): float(row["trust_score"]) for row in rows}

    @_synchronized
    def get_sources_by_ids(self, source_ids: list[str]) -> dict[str, SourceRecord]:
        """Return mapping of source_id -> SourceRecord for UI provenance cards."""
        if not source_ids:
            return {}
        unique_ids = list(dict.fromkeys(source_ids))
        placeholders = ",".join("?" for _ in unique_ids)
        rows = self._conn.execute(
            f"SELECT * FROM sources WHERE id IN ({placeholders})",
            unique_ids,
        ).fetchall()
        return {str(row["id"]): self._row_to_source(row) for row in rows}

    @_synchronized
    def get_memory(self, memory_id: str, *, namespace: str | None = None) -> MemoryRecord | None:
        """Fetch a single memory by ID (optionally scoped by namespace)."""
        if namespace is not None:
            row = self._conn.execute(
                "SELECT * FROM memories WHERE id = ? AND namespace = ?",
                (memory_id, namespace),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM memories WHERE id = ?",
                (memory_id,),
            ).fetchone()
        return self._row_to_memory(row) if row is not None else None

    @_synchronized
    def find_candidates(
        self,
        *,
        namespace: str,
        subject_key: str | None,
        query_text: str,
        limit: int = 10,
        include_inactive: bool = True,
    ) -> list[MemoryRecord]:
        """Retrieve candidate memories using normalized subject_key + FTS5 match."""
        status_clause = "" if include_inactive else "AND status = 'active'"
        seen: dict[str, MemoryRecord] = {}

        if subject_key and subject_key != "unknown":
            subj_rows = self._conn.execute(
                f"""
                SELECT * FROM memories
                WHERE namespace = ? AND subject_key = ? {status_clause}
                ORDER BY
                    CASE status WHEN 'active' THEN 0 ELSE 1 END,
                    COALESCE(valid_from, ingested_at) DESC,
                    rowid DESC
                LIMIT ?
                """,
                (namespace, subject_key, limit),
            ).fetchall()
            for row in subj_rows:
                rec = self._row_to_memory(row)
                seen[rec.id] = rec

        tokens = expand_predicate_search_tokens(tokenize_for_fts(query_text), query_text)
        fts_query = build_fts_match_query(tokens)
        if fts_query and len(seen) < limit:
            fts_rows = self._conn.execute(
                f"""
                SELECT m.*
                FROM memory_fts f
                JOIN memories m ON m.id = f.memory_id
                WHERE f.namespace = ? AND memory_fts MATCH ? {status_clause}
                ORDER BY
                    CASE m.status WHEN 'active' THEN 0 ELSE 1 END,
                    bm25(memory_fts) ASC
                LIMIT ?
                """,
                (namespace, fts_query, limit),
            ).fetchall()
            for row in fts_rows:
                rec = self._row_to_memory(row)
                if rec.id not in seen:
                    seen[rec.id] = rec

        return list(seen.values())[:limit]

    @_synchronized
    def find_memories_by_subject(
        self,
        *,
        namespace: str,
        subject_key: str,
        active_only: bool = True,
    ) -> list[MemoryRecord]:
        """Look up memories sharing a canonical subject key (used for DEPENDS_ON edges)."""
        clause = "AND status = 'active'" if active_only else ""
        rows = self._conn.execute(
            f"""
            SELECT * FROM memories
            WHERE namespace = ? AND subject_key = ? {clause}
            ORDER BY COALESCE(valid_from, ingested_at) DESC, rowid DESC
            """,
            (namespace, subject_key),
        ).fetchall()
        return [self._row_to_memory(r) for r in rows]

    @_synchronized
    def apply_decision_transaction(
        self,
        *,
        namespace: str,
        new_memory: MemoryRecord | None,
        updates: list[MemoryIntervalUpdate],
        edges: list[PendingEdge],
        decision_event: DecisionEventRecord,
    ) -> IngestResponse:
        """Persist intervals, new memory, FTS index, edges, and audit log atomically."""
        affected_ids: list[str] = [u.memory_id for u in updates]
        inserted_edges: list[MemoryEdgeRecord] = []

        with self._transaction() as conn:
            for upd in updates:
                conn.execute(
                    """
                    UPDATE memories
                    SET status = ?, valid_to = ?, updated_at = ?
                    WHERE id = ? AND namespace = ?
                    """,
                    (upd.new_status, upd.valid_to, upd.updated_at, upd.memory_id, namespace),
                )

            if new_memory is not None:
                ctx_json = json.dumps(new_memory.context_tags, sort_keys=True)
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, namespace, raw_text, normalized_claim, subject_key,
                        predicate_key, object_value, context_tags_json,
                        valid_from, valid_to, date_precision, ingested_at,
                        status, confidence, source_id, root_memory_id,
                        extraction_engine, extraction_provider, model_version,
                        prompt_version, created_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?
                    )
                    """,
                    (
                        new_memory.id,
                        new_memory.namespace,
                        new_memory.raw_text,
                        new_memory.normalized_claim,
                        new_memory.subject_key,
                        new_memory.predicate_key,
                        new_memory.object_value,
                        ctx_json,
                        new_memory.valid_from,
                        new_memory.valid_to,
                        new_memory.date_precision,
                        new_memory.ingested_at,
                        new_memory.status,
                        new_memory.confidence,
                        new_memory.source_id,
                        new_memory.root_memory_id,
                        new_memory.extraction_engine,
                        new_memory.extraction_provider,
                        new_memory.model_version,
                        new_memory.prompt_version,
                        new_memory.created_at,
                        new_memory.updated_at,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO memory_fts (
                        memory_id, namespace, subject_key, predicate_key,
                        object_value, normalized_claim, context_tags_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_memory.id,
                        new_memory.namespace,
                        new_memory.subject_key.replace("_", " "),
                        new_memory.predicate_key.replace("_", " "),
                        new_memory.object_value,
                        new_memory.normalized_claim,
                        _context_tags_to_fts_text(new_memory.context_tags),
                    ),
                )

            conn.execute(
                """
                INSERT INTO decision_events (
                    id, namespace, input_text, source_id, candidate_ids_json,
                    is_novel, decision, resulting_memory_id, reason,
                    conflicting_memory_ids_json, conflict_reason,
                    decision_engine, provider, model_version, prompt_version,
                    latency_ms, token_usage_json, validation_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision_event.id,
                    decision_event.namespace,
                    decision_event.input_text,
                    decision_event.source_id,
                    json.dumps(decision_event.candidate_ids),
                    1 if decision_event.is_novel else 0,
                    decision_event.decision,
                    decision_event.resulting_memory_id,
                    decision_event.reason,
                    json.dumps(decision_event.conflicting_memory_ids),
                    decision_event.conflict_reason,
                    decision_event.decision_engine,
                    decision_event.provider,
                    decision_event.model_version,
                    decision_event.prompt_version,
                    decision_event.latency_ms,
                    json.dumps(decision_event.token_usage, sort_keys=True),
                    decision_event.validation_status,
                    decision_event.created_at,
                ),
            )

            for edge_spec in edges:
                edge_id = _new_id("edge")
                edge_rec = MemoryEdgeRecord(
                    id=edge_id,
                    namespace=namespace,
                    from_memory_id=edge_spec.from_memory_id,
                    to_memory_id=edge_spec.to_memory_id,
                    relation_type=edge_spec.relation_type,
                    reason=edge_spec.reason,
                    confidence=edge_spec.confidence,
                    decision_event_id=decision_event.id,
                    created_at=decision_event.created_at,
                )
                conn.execute(
                    """
                    INSERT INTO memory_edges (
                        id, namespace, from_memory_id, to_memory_id,
                        relation_type, reason, confidence, decision_event_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        edge_rec.id,
                        edge_rec.namespace,
                        edge_rec.from_memory_id,
                        edge_rec.to_memory_id,
                        edge_rec.relation_type,
                        edge_rec.reason,
                        edge_rec.confidence,
                        edge_rec.decision_event_id,
                        edge_rec.created_at,
                    ),
                )
                inserted_edges.append(edge_rec)

        affected_memories: list[MemoryRecord] = []
        for mid in affected_ids:
            rec = self.get_memory(mid, namespace=namespace)
            if rec is not None:
                affected_memories.append(rec)

        impacted_dependents = self._get_impacted_dependents(
            namespace=namespace, target_ids=affected_ids
        )
        return IngestResponse(
            decision_event=decision_event,
            memory=new_memory,
            affected_memories=affected_memories,
            edges=inserted_edges,
            impacted_dependents=impacted_dependents,
        )

    def _get_impacted_dependents(
        self,
        *,
        namespace: str,
        target_ids: list[str],
    ) -> list[MemoryRecord]:
        """Return active dependents linked to changed targets or their prior lineage."""
        if not target_ids:
            return []
        placeholders = ",".join("?" for _ in target_ids)
        params: list[Any] = [namespace, *target_ids, namespace, namespace]
        rows = self._conn.execute(
            f"""
            WITH RECURSIVE lineage(id) AS (
                SELECT m.id
                FROM memories m
                WHERE m.namespace = ? AND m.id IN ({placeholders})
                UNION
                SELECT e.to_memory_id
                FROM memory_edges e
                JOIN lineage l ON e.from_memory_id = l.id
                WHERE e.namespace = ?
                  AND e.relation_type IN ('MODIFIES', 'SUPERSEDES')
            )
            SELECT DISTINCT m.*
            FROM memory_edges e
            JOIN lineage l ON e.to_memory_id = l.id
            JOIN memories m ON m.id = e.from_memory_id
            WHERE e.namespace = ?
              AND e.relation_type = 'DEPENDS_ON'
              AND m.status = 'active'
              AND m.id NOT IN (SELECT id FROM lineage)
            """,
            params,
        ).fetchall()
        return [self._row_to_memory(r) for r in rows]

    @_synchronized
    def query_memories(
        self,
        *,
        namespace: str,
        query_text: str,
        mode: QueryMode = "current",
        as_of: str | None = None,
        context_tags: dict[str, str] | None = None,
        limit: int = 10,
    ) -> list[QueryResultItem]:
        """Query memories filtered deterministically by temporal mode and context."""
        norm_ctx = normalize_context_tags(context_tags)
        tokens = expand_predicate_search_tokens(tokenize_for_fts(query_text), query_text)
        fts_query = build_fts_match_query(tokens)

        scored_rows: list[tuple[sqlite3.Row, float]] = []
        if fts_query:
            rows = self._conn.execute(
                """
                SELECT m.*, (-bm25(memory_fts)) AS fts_score
                FROM memory_fts f
                JOIN memories m ON m.id = f.memory_id
                WHERE f.namespace = ? AND memory_fts MATCH ?
                ORDER BY fts_score DESC, COALESCE(m.valid_from, m.ingested_at) DESC
                """,
                (namespace, fts_query),
            ).fetchall()
            scored_rows = [(r, float(r["fts_score"])) for r in rows]
        else:
            rows = self._conn.execute(
                """
                SELECT m.*, 0.0 AS fts_score
                FROM memories m
                WHERE m.namespace = ?
                ORDER BY COALESCE(m.valid_from, m.ingested_at) DESC, m.rowid DESC
                """,
                (namespace,),
            ).fetchall()
            scored_rows = [(r, 0.0) for r in rows]

        results: list[QueryResultItem] = []
        for row, fts_score in scored_rows:
            mem = self._row_to_memory(row)

            if not self._matches_temporal_mode(mem, mode=mode, as_of=as_of):
                continue

            if norm_ctx and context_relation(mem.context_tags, norm_ctx) == "disjoint":
                continue

            src_row = self._conn.execute(
                "SELECT * FROM sources WHERE id = ?",
                (mem.source_id,),
            ).fetchone()
            assert src_row is not None
            src = self._row_to_source(src_row)

            edges = self.get_edges_for_memory(mem.id, namespace=namespace)
            warnings = [
                f"{e.relation_type}: {e.reason}" for e in edges if e.relation_type == "CONTRADICTS"
            ]

            context_bonus = 1.0 if (norm_ctx and mem.context_tags == norm_ctx) else 0.0
            active_bonus = 0.5 if (mode in ("current", "all") and mem.status == "active") else 0.0
            recency_bonus = 0.0
            if mode == "current":
                ts_dt = parse_utc_datetime(mem.valid_from or mem.ingested_at)
                if ts_dt is not None:
                    # Bounded [0.0, 0.25] recency tie-breaker across 2020-2030
                    years_since_2020 = max(0.0, min(10.0, ts_dt.year - 2020 + ts_dt.month / 12.0))
                    recency_bonus = 0.025 * years_since_2020
            relevance = round(
                fts_score + mem.confidence + context_bonus + active_bonus + recency_bonus, 4
            )
            results.append(
                QueryResultItem(
                    memory=mem,
                    source=src,
                    edges=edges,
                    contradiction_warnings=warnings,
                    relevance_score=relevance,
                )
            )

        results.sort(
            key=lambda item: (
                item.relevance_score,
                item.memory.valid_from or item.memory.ingested_at,
            ),
            reverse=True,
        )
        return results[:limit]

    @staticmethod
    def _matches_temporal_mode(mem: MemoryRecord, *, mode: QueryMode, as_of: str | None) -> bool:
        if mode == "all":
            return True
        if mode == "current":
            return mem.status == "active" and mem.valid_to is None
        if mode == "historical":
            return mem.status in ("superseded", "modified", "retracted") or mem.valid_to is not None
        if mode == "as_of":
            if as_of is None:
                return False
            return is_valid_at(mem.valid_from, mem.valid_to, as_of)
        return False

    @_synchronized
    def get_edges_for_memory(self, memory_id: str, *, namespace: str) -> list[MemoryEdgeRecord]:
        """Return all incoming and outgoing graph edges touching a memory."""
        rows = self._conn.execute(
            """
            SELECT * FROM memory_edges
            WHERE namespace = ? AND (from_memory_id = ? OR to_memory_id = ?)
            ORDER BY created_at ASC, rowid ASC
            """,
            (namespace, memory_id, memory_id),
        ).fetchall()
        return [self._row_to_edge(r) for r in rows]

    @_synchronized
    def get_graph(self, *, namespace: str) -> tuple[list[MemoryRecord], list[MemoryEdgeRecord]]:
        """Return all memories and edges in a namespace for graph inspection."""
        mem_rows = self._conn.execute(
            """
            SELECT * FROM memories
            WHERE namespace = ?
            ORDER BY COALESCE(valid_from, ingested_at) ASC, rowid ASC
            """,
            (namespace,),
        ).fetchall()
        edge_rows = self._conn.execute(
            """
            SELECT * FROM memory_edges
            WHERE namespace = ?
            ORDER BY created_at ASC, rowid ASC
            """,
            (namespace,),
        ).fetchall()
        return [self._row_to_memory(r) for r in mem_rows], [self._row_to_edge(r) for r in edge_rows]

    @_synchronized
    def get_timeline(self, *, namespace: str, as_of: str | None = None) -> TimelineResponse:
        """Return point-in-time valid memories plus ordered decision events up to `as_of`."""
        mem_rows = self._conn.execute(
            """
            SELECT * FROM memories
            WHERE namespace = ?
            ORDER BY COALESCE(valid_from, ingested_at) ASC, rowid ASC
            """,
            (namespace,),
        ).fetchall()
        all_memories = [self._row_to_memory(r) for r in mem_rows]

        if as_of is not None:
            active_at = [m for m in all_memories if is_valid_at(m.valid_from, m.valid_to, as_of)]
        else:
            active_at = [m for m in all_memories if m.status == "active" and m.valid_to is None]

        checkpoints = sorted(
            {ts for m in all_memories for ts in (m.valid_from, m.valid_to) if ts is not None}
            | {m.ingested_at for m in all_memories if m.valid_from is None}
        )

        ev_rows = self._conn.execute(
            """
            SELECT * FROM decision_events
            WHERE namespace = ?
            ORDER BY created_at ASC, rowid ASC
            """,
            (namespace,),
        ).fetchall()

        return TimelineResponse(
            namespace=namespace,
            as_of=as_of,
            active_at_as_of=active_at,
            events=[self._row_to_event(r) for r in ev_rows],
            checkpoints=checkpoints,
        )

    @_synchronized
    def list_memories(
        self,
        *,
        namespace: str,
        status: MemoryStatus | None = None,
        limit: int = 100,
    ) -> list[MemoryRecord]:
        """List memories in a namespace ordered newest-first, optionally filtered by status."""
        if status is not None:
            rows = self._conn.execute(
                """
                SELECT * FROM memories
                WHERE namespace = ? AND status = ?
                ORDER BY COALESCE(valid_from, ingested_at) DESC, rowid DESC
                LIMIT ?
                """,
                (namespace, status, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM memories
                WHERE namespace = ?
                ORDER BY COALESCE(valid_from, ingested_at) DESC, rowid DESC
                LIMIT ?
                """,
                (namespace, limit),
            ).fetchall()
        return [self._row_to_memory(r) for r in rows]

    @_synchronized
    def get_all_impacted_dependent_ids(self, *, namespace: str) -> list[str]:
        """Return active memory IDs with a DEPENDS_ON edge to a non-active target memory."""
        rows = self._conn.execute(
            """
            SELECT DISTINCT e.from_memory_id
            FROM memory_edges e
            JOIN memories src ON src.id = e.from_memory_id
            JOIN memories dst ON dst.id = e.to_memory_id
            WHERE e.namespace = ?
              AND e.relation_type = 'DEPENDS_ON'
              AND src.status = 'active'
              AND dst.status != 'active'
            ORDER BY e.from_memory_id ASC
            """,
            (namespace,),
        ).fetchall()
        return [str(r["from_memory_id"]) for r in rows]

    @_synchronized
    def reset_namespace(self, *, namespace: str) -> dict[str, int]:
        """Delete all memories, edges, decisions, and naive records in `namespace`."""
        with self._transaction() as conn:
            edges_del = conn.execute(
                "DELETE FROM memory_edges WHERE namespace = ?",
                (namespace,),
            ).rowcount
            conn.execute("DELETE FROM memory_fts WHERE namespace = ?", (namespace,))
            mem_del = conn.execute(
                "DELETE FROM memories WHERE namespace = ?",
                (namespace,),
            ).rowcount
            ev_del = conn.execute(
                "DELETE FROM decision_events WHERE namespace = ?",
                (namespace,),
            ).rowcount
            naive_del = conn.execute(
                "DELETE FROM naive_memories WHERE namespace = ?",
                (namespace,),
            ).rowcount
            conn.execute(
                """
                DELETE FROM sources
                WHERE id NOT IN (SELECT source_id FROM memories)
                  AND id NOT IN (SELECT source_id FROM decision_events)
                """
            )
        return {
            "edges": max(0, edges_del),
            "memories": max(0, mem_del),
            "decision_events": max(0, ev_del),
            "naive_memories": max(0, naive_del),
        }

    @_synchronized
    def list_decisions(self, *, namespace: str, limit: int = 50) -> list[DecisionEventRecord]:
        """List recent decision audit events (newest first)."""
        rows = self._conn.execute(
            """
            SELECT * FROM decision_events
            WHERE namespace = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (namespace, limit),
        ).fetchall()
        return [self._row_to_event(r) for r in rows]
