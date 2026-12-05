"""Strict Pydantic v2 schemas for MemoryMesh domain models, LLM contracts, and API DTOs."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

DecisionType = Literal["REPLACE", "MODIFY", "COEXIST", "REJECT"]
MemoryStatus = Literal["active", "superseded", "modified", "rejected", "retracted"]
RelationType = Literal[
    "SUPERSEDES",
    "MODIFIES",
    "COEXISTS_WITH",
    "CONTRADICTS",
    "DEPENDS_ON",
    "SUPPORTS",
]
DatePrecision = Literal["exact", "approximate", "inferred_ingest", "missing"]
SourceType = Literal[
    "user_direct",
    "official_doc",
    "system_event",
    "assistant_inferred",
    "untrusted_external",
    "manual_demo",
]
QueryMode = Literal["current", "historical", "as_of", "all"]
DecisionEngineType = Literal[
    "llm",
    "rule_baseline",
    "rule_fallback",
    "policy_guard",
    "scripted_showcase",
]


class SourceInput(BaseModel):
    """Provenance metadata attached to an incoming claim."""

    name: str = Field(min_length=1, max_length=120)
    source_type: SourceType = "user_direct"
    trust_score: float = Field(default=0.8, ge=0.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SourceRecord(BaseModel):
    """Persisted provenance source row."""

    id: str
    name: str
    source_type: SourceType
    trust_score: float = Field(ge=0.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class ExtractedClaim(BaseModel):
    """Structured claim produced by an LLM or rule extractor (untrusted until validated)."""

    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=200)
    predicate: str = Field(min_length=1, max_length=120)
    object_value: str = Field(min_length=1, max_length=500)
    normalized_claim: str = Field(min_length=1, max_length=1000)
    context_tags: dict[str, str] = Field(default_factory=dict)
    valid_from_text: str | None = Field(default=None, max_length=120)
    valid_to_text: str | None = Field(default=None, max_length=120)
    date_precision: DatePrecision = "missing"
    depends_on_subjects: list[str] = Field(default_factory=list)
    extraction_confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    is_negation_or_retirement: bool = False


class ConflictDecisionProposal(BaseModel):
    """Structured decision proposal from an LLM or rule decider (validated by Python policy)."""

    model_config = ConfigDict(extra="forbid")

    decision: DecisionType
    target_memory_ids: list[str] = Field(default_factory=list)
    relation_type: RelationType | None = None
    reason: str = Field(min_length=1, max_length=1000)
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    is_novel: bool = False
    proposed_valid_from: str | None = Field(default=None, max_length=120)
    dependency_targets: list[str] = Field(default_factory=list)


class MemoryRecord(BaseModel):
    """Persisted memory node with bitemporal intervals, provenance, and confidence."""

    id: str
    namespace: str
    raw_text: str
    normalized_claim: str
    subject_key: str
    predicate_key: str
    object_value: str
    context_tags: dict[str, str] = Field(default_factory=dict)
    valid_from: str | None = None
    valid_to: str | None = None
    date_precision: DatePrecision = "missing"
    ingested_at: str
    status: MemoryStatus
    confidence: float = Field(ge=0.0, le=1.0)
    source_id: str
    root_memory_id: str | None = None
    extraction_engine: str
    extraction_provider: str
    model_version: str
    prompt_version: str
    created_at: str
    updated_at: str


class MemoryEdgeRecord(BaseModel):
    """Persisted directed graph relationship between two memories."""

    id: str
    namespace: str
    from_memory_id: str
    to_memory_id: str
    relation_type: RelationType
    reason: str
    confidence: float = Field(ge=0.0, le=1.0)
    decision_event_id: str
    created_at: str


class DecisionEventRecord(BaseModel):
    """Immutable audit log of every ingestion decision (including REJECT)."""

    id: str
    namespace: str
    input_text: str
    source_id: str
    candidate_ids: list[str] = Field(default_factory=list)
    is_novel: bool
    decision: DecisionType
    resulting_memory_id: str | None = None
    reason: str
    conflicting_memory_ids: list[str] = Field(default_factory=list)
    conflict_reason: str | None = None
    decision_engine: DecisionEngineType
    provider: str
    model_version: str
    prompt_version: str
    latency_ms: int = Field(ge=0)
    token_usage: dict[str, Any] = Field(default_factory=dict)
    validation_status: str
    created_at: str


class NaiveMemoryRecord(BaseModel):
    """Append-only naive memory entry used for side-by-side demo comparison."""

    id: str
    namespace: str
    raw_text: str
    source_id: str
    ingested_at: str


class IngestRequest(BaseModel):
    """Input payload for ingesting a new statement into MemoryMesh."""

    text: str = Field(min_length=1, max_length=2000)
    namespace: str = Field(default="default", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    source: SourceInput = Field(
        default_factory=lambda: SourceInput(
            name="user_input", source_type="user_direct", trust_score=0.85
        )
    )
    valid_from: str | None = Field(default=None, max_length=120)
    context_tags: dict[str, str] = Field(default_factory=dict)
    mirror_naive: bool = True


class IngestResponse(BaseModel):
    """Full explainable outcome of an ingestion transaction."""

    decision_event: DecisionEventRecord
    memory: MemoryRecord | None = None
    affected_memories: list[MemoryRecord] = Field(default_factory=list)
    edges: list[MemoryEdgeRecord] = Field(default_factory=list)
    impacted_dependents: list[MemoryRecord] = Field(default_factory=list)
    failover_notices: list[str] = Field(default_factory=list)


class QueryRequest(BaseModel):
    """Temporal and context-aware retrieval request."""

    query: str = Field(min_length=1, max_length=1000)
    namespace: str = Field(default="default", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    mode: QueryMode = "current"
    as_of: str | None = Field(default=None, max_length=120)
    context_tags: dict[str, str] = Field(default_factory=dict)
    limit: int = Field(default=10, ge=1, le=50)
    auto_temporal: bool = False


class QueryResultItem(BaseModel):
    """Retrieved memory enriched with provenance, edges, and contradiction warnings."""

    memory: MemoryRecord
    source: SourceRecord
    edges: list[MemoryEdgeRecord] = Field(default_factory=list)
    contradiction_warnings: list[str] = Field(default_factory=list)
    relevance_score: float = 0.0


class QueryResponse(BaseModel):
    """Temporal/context retrieval response."""

    query: str
    namespace: str
    mode: QueryMode
    as_of: str | None = None
    context_tags: dict[str, str] = Field(default_factory=dict)
    results: list[QueryResultItem] = Field(default_factory=list)


class TimelineResponse(BaseModel):
    """Point-in-time snapshot and ordered decision events for the time-travel slider."""

    namespace: str
    as_of: str | None = None
    active_at_as_of: list[MemoryRecord] = Field(default_factory=list)
    events: list[DecisionEventRecord] = Field(default_factory=list)
    checkpoints: list[str] = Field(default_factory=list)


class NaiveComparisonResponse(BaseModel):
    """Side-by-side comparison of MemoryMesh retrieval vs append-only keyword retrieval."""

    query: str
    namespace: str
    as_of: str | None = None
    naive_label: str = "Append-only store (keyword retrieval, no conflict resolution)"
    memorymesh_results: list[QueryResultItem] = Field(default_factory=list)
    naive_results: list[NaiveMemoryRecord] = Field(default_factory=list)


class GraphResponse(BaseModel):
    """Full memory graph snapshot with source provenance and impacted dependency IDs."""

    namespace: str
    nodes: list[MemoryRecord] = Field(default_factory=list)
    edges: list[MemoryEdgeRecord] = Field(default_factory=list)
    sources: dict[str, SourceRecord] = Field(default_factory=dict)
    impacted_memory_ids: list[str] = Field(default_factory=list)


class MemoriesListResponse(BaseModel):
    """Filtered list of memories for inspection."""

    namespace: str
    count: int
    memories: list[MemoryRecord] = Field(default_factory=list)


class DecisionsListResponse(BaseModel):
    """Audit feed of recent conflict resolution decisions."""

    namespace: str
    count: int
    decisions: list[DecisionEventRecord] = Field(default_factory=list)


class DemoSeedRequest(BaseModel):
    """Request to seed or replay the 7-step scripted conflict scenario."""

    namespace: str = Field(default="demo", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    use_recorded: bool = True
    reset: bool = True


class DemoShowcaseRequest(BaseModel):
    """Request to seed the deterministic all-legend showcase without LLM calls."""

    namespace: str = Field(default="demo_showcase", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    reset: bool = True


class DemoResetRequest(BaseModel):
    """Request to clear a demo* namespace."""

    namespace: str = Field(default="demo", pattern=r"^[a-zA-Z0-9_-]{1,64}$")


class DemoSeedStepResult(BaseModel):
    """Outcome of a single step in the 7-step conflict demo."""

    step: int
    title: str
    response: IngestResponse


class DemoSeedResponse(BaseModel):
    """Full result of seeding/replaying the scripted conflict scenario."""

    namespace: str
    mode_label: str
    recorded_run: bool
    steps: list[DemoSeedStepResult] = Field(default_factory=list)


class ErrorDetail(BaseModel):
    """Structured error body returned on all 4xx/5xx API failures."""

    code: str
    message: str
    request_id: str
    details: list[dict[str, Any]] = Field(default_factory=list)


class StandardErrorResponse(BaseModel):
    """Top-level error wrapper."""

    error: ErrorDetail
