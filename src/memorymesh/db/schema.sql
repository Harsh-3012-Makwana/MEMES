PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    source_type TEXT NOT NULL,
    trust_score REAL NOT NULL CHECK (trust_score >= 0.0 AND trust_score <= 1.0),
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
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
    status TEXT NOT NULL CHECK (
        status IN ('active', 'superseded', 'modified', 'rejected', 'retracted')
    ),
    confidence REAL NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
    source_id TEXT NOT NULL REFERENCES sources(id),
    root_memory_id TEXT,
    extraction_engine TEXT NOT NULL,
    extraction_provider TEXT NOT NULL,
    model_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memories_ns_status
    ON memories (namespace, status);

CREATE INDEX IF NOT EXISTS idx_memories_ns_subject_predicate
    ON memories (namespace, subject_key, predicate_key);

CREATE INDEX IF NOT EXISTS idx_memories_ns_validity
    ON memories (namespace, valid_from, valid_to);

CREATE TABLE IF NOT EXISTS decision_events (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL DEFAULT 'default',
    input_text TEXT NOT NULL,
    source_id TEXT NOT NULL REFERENCES sources(id),
    candidate_ids_json TEXT NOT NULL DEFAULT '[]',
    is_novel INTEGER NOT NULL CHECK (is_novel IN (0, 1)),
    decision TEXT NOT NULL CHECK (decision IN ('REPLACE', 'MODIFY', 'COEXIST', 'REJECT')),
    resulting_memory_id TEXT,
    reason TEXT NOT NULL,
    conflicting_memory_ids_json TEXT NOT NULL DEFAULT '[]',
    conflict_reason TEXT,
    decision_engine TEXT NOT NULL,
    provider TEXT NOT NULL,
    model_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    token_usage_json TEXT NOT NULL DEFAULT '{}',
    validation_status TEXT NOT NULL DEFAULT 'valid',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_decision_events_ns_created
    ON decision_events (namespace, created_at);

CREATE TABLE IF NOT EXISTS memory_edges (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL DEFAULT 'default',
    from_memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    to_memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL CHECK (
        relation_type IN (
            'SUPERSEDES',
            'MODIFIES',
            'COEXISTS_WITH',
            'CONTRADICTS',
            'DEPENDS_ON',
            'SUPPORTS'
        )
    ),
    reason TEXT NOT NULL,
    confidence REAL NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
    decision_event_id TEXT NOT NULL REFERENCES decision_events(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_edges_from
    ON memory_edges (from_memory_id, relation_type);

CREATE INDEX IF NOT EXISTS idx_edges_to
    ON memory_edges (to_memory_id, relation_type);

CREATE TABLE IF NOT EXISTS naive_memories (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL DEFAULT 'default',
    raw_text TEXT NOT NULL,
    source_id TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_naive_memories_ns_ingested
    ON naive_memories (namespace, ingested_at);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    memory_id UNINDEXED,
    namespace UNINDEXED,
    subject_key,
    predicate_key,
    object_value,
    normalized_claim,
    context_tags_text
);
