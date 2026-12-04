"""Integration tests for transactional SQLite store, FTS5 search, timeline, and naive store."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from memorymesh.db.store import MemoryIntervalUpdate, MemoryStore, PendingEdge
from memorymesh.schemas import (
    DecisionEventRecord,
    MemoryRecord,
    SourceInput,
)


def _make_memory(
    *,
    mem_id: str,
    raw_text: str,
    subject_key: str = "server_a",
    predicate_key: str = "python_version",
    object_value: str = "3.10",
    source_id: str,
    valid_from: str = "2025-01-01T00:00:00Z",
    valid_to: str | None = None,
    status: str = "active",
    context_tags: dict[str, str] | None = None,
    ingested_at: str = "2026-12-01T10:00:00Z",
) -> MemoryRecord:
    return MemoryRecord(
        id=mem_id,
        namespace="demo",
        raw_text=raw_text,
        normalized_claim=raw_text.lower(),
        subject_key=subject_key,
        predicate_key=predicate_key,
        object_value=object_value,
        context_tags=context_tags or {},
        valid_from=valid_from,
        valid_to=valid_to,
        date_precision="exact",
        ingested_at=ingested_at,
        status=status,  # type: ignore[arg-type]
        confidence=0.9,
        source_id=source_id,
        root_memory_id=None,
        extraction_engine="rule_baseline",
        extraction_provider="none",
        model_version="rule-v1",
        prompt_version="none",
        created_at=ingested_at,
        updated_at=ingested_at,
    )


def _make_event(
    *,
    event_id: str,
    input_text: str,
    source_id: str,
    decision: str,
    resulting_memory_id: str | None,
    candidate_ids: list[str] | None = None,
    is_novel: bool = True,
    created_at: str = "2026-12-01T10:00:00Z",
) -> DecisionEventRecord:
    return DecisionEventRecord(
        id=event_id,
        namespace="demo",
        input_text=input_text,
        source_id=source_id,
        candidate_ids=candidate_ids or [],
        is_novel=is_novel,
        decision=decision,  # type: ignore[arg-type]
        resulting_memory_id=resulting_memory_id,
        reason=f"Test decision: {decision}",
        decision_engine="rule_baseline",
        provider="none",
        model_version="rule-v1",
        prompt_version="none",
        latency_ms=1,
        token_usage={},
        validation_status="valid",
        created_at=created_at,
    )


def test_atomic_replace_dependency_impact_and_timeline(tmp_path: Path) -> None:
    """Test REPLACE closes prior interval, flags DEPENDS_ON, and supports as_of queries."""
    db_file = tmp_path / "test_memorymesh.db"
    with MemoryStore(db_file) as store:
        src = store.ensure_source(
            SourceInput(name="devops_log", source_type="system_event", trust_score=0.95)
        )

        # 1. Store Server A Python 3.10 (Jan 2025)
        mem_310 = _make_memory(
            mem_id="mem_310",
            raw_text="Server A uses Python 3.10.",
            object_value="3.10",
            source_id=src.id,
            valid_from="2025-01-01T00:00:00Z",
        )
        store.apply_decision_transaction(
            namespace="demo",
            new_memory=mem_310,
            updates=[],
            edges=[],
            decision_event=_make_event(
                event_id="evt_1",
                input_text=mem_310.raw_text,
                source_id=src.id,
                decision="COEXIST",
                resulting_memory_id="mem_310",
                is_novel=True,
            ),
        )

        # 2. Store a dependent memory pointing DEPENDS_ON -> mem_310
        mem_dep = _make_memory(
            mem_id="mem_dep",
            raw_text="Build script requires Server A Python 3.10 wheel.",
            subject_key="build_script",
            predicate_key="runtime_dependency",
            object_value="python_3.10",
            source_id=src.id,
            valid_from="2025-02-01T00:00:00Z",
        )
        store.apply_decision_transaction(
            namespace="demo",
            new_memory=mem_dep,
            updates=[],
            edges=[
                PendingEdge(
                    from_memory_id="mem_dep",
                    to_memory_id="mem_310",
                    relation_type="DEPENDS_ON",
                    reason="Build script relies on Server A Python runtime",
                    confidence=0.9,
                )
            ],
            decision_event=_make_event(
                event_id="evt_2",
                input_text=mem_dep.raw_text,
                source_id=src.id,
                decision="COEXIST",
                resulting_memory_id="mem_dep",
                candidate_ids=["mem_310"],
                is_novel=False,
            ),
        )

        # 3. Replace Python 3.10 with 3.12 (Nov 2026) -> should flag mem_dep
        mem_312 = _make_memory(
            mem_id="mem_312",
            raw_text="Server A migrated to Python 3.12.",
            object_value="3.12",
            source_id=src.id,
            valid_from="2026-11-01T00:00:00Z",
            ingested_at="2026-12-01T10:05:00Z",
        )
        resp = store.apply_decision_transaction(
            namespace="demo",
            new_memory=mem_312,
            updates=[
                MemoryIntervalUpdate(
                    memory_id="mem_310",
                    new_status="superseded",
                    valid_to="2026-11-01T00:00:00Z",
                    updated_at="2026-12-01T10:05:00Z",
                )
            ],
            edges=[
                PendingEdge(
                    from_memory_id="mem_312",
                    to_memory_id="mem_310",
                    relation_type="SUPERSEDES",
                    reason="Python upgraded from 3.10 to 3.12",
                    confidence=0.95,
                )
            ],
            decision_event=_make_event(
                event_id="evt_3",
                input_text=mem_312.raw_text,
                source_id=src.id,
                decision="REPLACE",
                resulting_memory_id="mem_312",
                candidate_ids=["mem_310"],
                is_novel=False,
                created_at="2026-12-01T10:05:00Z",
            ),
        )

        assert len(resp.affected_memories) == 1
        assert resp.affected_memories[0].status == "superseded"
        assert resp.affected_memories[0].valid_to == "2026-11-01T00:00:00Z"
        assert [d.id for d in resp.impacted_dependents] == ["mem_dep"]

        # Current vs historical vs as_of queries (strict rank order preserved)
        current = store.query_memories(
            namespace="demo", query_text="Server A Python", mode="current"
        )
        current_ids = [item.memory.id for item in current]
        assert current_ids == ["mem_312", "mem_dep"]

        historical = store.query_memories(
            namespace="demo", query_text="Server A Python", mode="historical"
        )
        assert [item.memory.id for item in historical] == ["mem_310"]

        as_of_mid = store.query_memories(
            namespace="demo",
            query_text="Server A Python",
            mode="as_of",
            as_of="2025-06-01T00:00:00Z",
        )
        as_of_ids = [item.memory.id for item in as_of_mid]
        assert as_of_ids == ["mem_dep", "mem_310"]
        assert "mem_312" not in as_of_ids

        # Timeline slider snapshot at 2025-06-01 even though ingested on 2026-12-01
        tl = store.get_timeline(namespace="demo", as_of="2025-06-01T00:00:00Z")
        assert [m.id for m in tl.active_at_as_of] == ["mem_310", "mem_dep"]
        assert len(tl.events) == 3


def test_context_filtering_fts_punctuation_and_naive_isolation(tmp_path: Path) -> None:
    """FTS handles punctuation safely, contexts stay isolated, and naive store appends all."""
    with MemoryStore(tmp_path / "ctx.db") as store:
        src = store.ensure_source(
            SourceInput(name="eng_note", source_type="user_direct", trust_score=0.9)
        )
        prod = _make_memory(
            mem_id="mem_prod",
            raw_text="Server A runs Python 3.12 in prod.",
            object_value="3.12",
            context_tags={"env": "prod"},
            source_id=src.id,
        )
        sandbox = _make_memory(
            mem_id="mem_sandbox",
            raw_text="Server A runs Python 3.13 in sandbox.",
            object_value="3.13",
            context_tags={"env": "sandbox"},
            source_id=src.id,
        )
        for idx, mem in enumerate([prod, sandbox], start=1):
            store.apply_decision_transaction(
                namespace="demo",
                new_memory=mem,
                updates=[],
                edges=[],
                decision_event=_make_event(
                    event_id=f"evt_{idx}",
                    input_text=mem.raw_text,
                    source_id=src.id,
                    decision="COEXIST",
                    resulting_memory_id=mem.id,
                ),
            )
            store.append_naive_memory(namespace="demo", raw_text=mem.raw_text, source_id=src.id)

        prod_res = store.query_memories(
            namespace="demo",
            query_text='Python 3.12? "Server A"',
            mode="current",
            context_tags={"env": "prod"},
        )
        assert [item.memory.id for item in prod_res] == ["mem_prod"]

        # Candidate search finds both within namespace and stays empty in another namespace
        cands = store.find_candidates(
            namespace="demo", subject_key="server_a", query_text="Python 3.12"
        )
        assert {m.id for m in cands} == {"mem_prod", "mem_sandbox"}
        assert (
            store.find_candidates(namespace="other_ns", subject_key="server_a", query_text="Python")
            == []
        )

        naive_res = store.search_naive_memories(namespace="demo", query="Server A Python")
        assert len(naive_res) == 2


def test_transaction_rolls_back_on_fk_violation(tmp_path: Path) -> None:
    """Foreign key failure inside transaction rolls back cleanly without partial writes."""
    with MemoryStore(tmp_path / "rollback.db") as store:
        src = store.ensure_source(
            SourceInput(name="user", source_type="user_direct", trust_score=0.8)
        )
        mem = _make_memory(
            mem_id="mem_bad",
            raw_text="Server A runs Python 3.12.",
            source_id=src.id,
        )
        bad_edge = PendingEdge(
            from_memory_id="mem_bad",
            to_memory_id="nonexistent_target",
            relation_type="SUPERSEDES",
            reason="Should trigger FK failure",
            confidence=0.9,
        )
        with pytest.raises(sqlite3.IntegrityError):
            store.apply_decision_transaction(
                namespace="demo",
                new_memory=mem,
                updates=[],
                edges=[bad_edge],
                decision_event=_make_event(
                    event_id="evt_bad",
                    input_text=mem.raw_text,
                    source_id=src.id,
                    decision="REPLACE",
                    resulting_memory_id="mem_bad",
                ),
            )
        assert store.get_memory("mem_bad", namespace="demo") is None
        assert store.list_decisions(namespace="demo") == []


def test_current_mode_orders_newest_active_memory_first(tmp_path: Path) -> None:
    """When two active memories tie on match quality, current mode returns newest first."""
    with MemoryStore(tmp_path / "order.db") as store:
        src = store.ensure_source(
            SourceInput(name="ops", source_type="system_event", trust_score=0.9)
        )
        older = _make_memory(
            mem_id="mem_older",
            raw_text="Gateway node handles API routing.",
            subject_key="gateway_node",
            predicate_key="role",
            object_value="API routing",
            source_id=src.id,
            valid_from="2025-03-01T00:00:00Z",
            ingested_at="2026-12-01T10:00:00Z",
        )
        newer = _make_memory(
            mem_id="mem_newer",
            raw_text="Gateway node handles auth routing.",
            subject_key="gateway_node",
            predicate_key="auth_role",
            object_value="auth routing",
            source_id=src.id,
            valid_from="2026-10-01T00:00:00Z",
            ingested_at="2026-12-01T10:05:00Z",
        )
        for idx, mem in enumerate([older, newer], start=1):
            store.apply_decision_transaction(
                namespace="demo",
                new_memory=mem,
                updates=[],
                edges=[],
                decision_event=_make_event(
                    event_id=f"evt_ord_{idx}",
                    input_text=mem.raw_text,
                    source_id=src.id,
                    decision="COEXIST",
                    resulting_memory_id=mem.id,
                ),
            )

        res = store.query_memories(namespace="demo", query_text="Gateway node", mode="current")
        assert [item.memory.id for item in res] == ["mem_newer", "mem_older"]


def test_decision_event_conflict_record_and_legacy_db_migration(tmp_path: Path) -> None:
    """Legacy SQLite DB without conflict columns migrates idempotently and persists conflicts."""
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE sources (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            source_type TEXT NOT NULL,
            trust_score REAL NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            namespace TEXT NOT NULL DEFAULT 'default',
            raw_text TEXT NOT NULL,
            normalized_claim TEXT NOT NULL,
            subject_key TEXT NOT NULL,
            predicate_key TEXT NOT NULL,
            object_value TEXT NOT NULL,
            context_tags_json TEXT NOT NULL DEFAULT '{}',
            valid_from TEXT,
            valid_to TEXT,
            date_precision TEXT NOT NULL DEFAULT 'missing',
            ingested_at TEXT NOT NULL,
            status TEXT NOT NULL,
            confidence REAL NOT NULL,
            source_id TEXT NOT NULL REFERENCES sources(id),
            root_memory_id TEXT,
            extraction_engine TEXT NOT NULL,
            extraction_provider TEXT NOT NULL,
            model_version TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE decision_events (
            id TEXT PRIMARY KEY,
            namespace TEXT NOT NULL DEFAULT 'default',
            input_text TEXT NOT NULL,
            source_id TEXT NOT NULL REFERENCES sources(id),
            candidate_ids_json TEXT NOT NULL DEFAULT '[]',
            is_novel INTEGER NOT NULL,
            decision TEXT NOT NULL,
            resulting_memory_id TEXT,
            reason TEXT NOT NULL,
            decision_engine TEXT NOT NULL,
            provider TEXT NOT NULL,
            model_version TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            token_usage_json TEXT NOT NULL DEFAULT '{}',
            validation_status TEXT NOT NULL DEFAULT 'valid',
            created_at TEXT NOT NULL
        );
        INSERT INTO sources VALUES (
            'src_old', 'doc', 'official_doc', 0.95, '{}', '2025-01-01T00:00:00Z'
        );
        INSERT INTO decision_events VALUES (
            'evt_old', 'demo', 'old claim', 'src_old', '[]', 1, 'COEXIST', NULL,
            'legacy event', 'rule_baseline', 'none', 'rule-v1', 'none', 1, '{}', 'valid',
            '2025-01-01T00:00:00Z'
        );
        """
    )
    conn.commit()
    conn.close()

    with MemoryStore(db_file) as store:
        # Idempotent second init leaves migrated columns intact
        store._init_schema()
        legacy_events = store.list_decisions(namespace="demo")
        assert len(legacy_events) == 1
        assert legacy_events[0].conflicting_memory_ids == []
        assert legacy_events[0].conflict_reason is None

        evt = DecisionEventRecord(
            id="evt_conflict",
            namespace="demo",
            input_text="api_service's python_version is Python 3.10 in production.",
            source_id="src_old",
            candidate_ids=["mem_active_312"],
            is_novel=False,
            decision="REJECT",
            resulting_memory_id=None,
            reason="Blocked by trust floor override.",
            conflicting_memory_ids=["mem_active_312"],
            conflict_reason=(
                "Active api_service.python_version is Python 3.12 (env=prod); "
                "rejected claim proposed Python 3.10."
            ),
            decision_engine="policy_guard",
            provider="groq",
            model_version="openai/gpt-oss-120b",
            prompt_version="decide_v2",
            latency_ms=42,
            token_usage={},
            validation_status="policy_rejected_trust_override",
            created_at="2026-10-01T10:00:00Z",
        )
        store.apply_decision_transaction(
            namespace="demo",
            new_memory=None,
            updates=[],
            edges=[],
            decision_event=evt,
        )

    with MemoryStore(db_file) as reopened:
        decisions = reopened.list_decisions(namespace="demo")
        assert decisions[0].id == "evt_conflict"
        assert decisions[0].conflicting_memory_ids == ["mem_active_312"]
        assert decisions[0].conflict_reason is not None
        assert "Python 3.12" in decisions[0].conflict_reason
