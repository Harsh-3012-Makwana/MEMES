"""Deterministic security guards, ID allow-list checks, and temporal policy resolver.

Hard Rules #7, #8, #9: Never trust raw LLM/decider output. Enforce trust floors,
prompt-injection blocks, candidate-ID allow-lists, and out-of-order temporal safety
deterministically in Python outside any model.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from memorymesh.config import Settings
from memorymesh.db.store import MemoryIntervalUpdate, PendingEdge
from memorymesh.normalize import (
    canonical_key,
    canonical_predicate,
    compare_timestamps,
    compute_confidence,
    context_relation,
    normalize_claim_text,
    normalize_context_tags,
    parse_timestamp,
)
from memorymesh.schemas import (
    ConflictDecisionProposal,
    DatePrecision,
    DecisionEngineType,
    DecisionEventRecord,
    DecisionType,
    ExtractedClaim,
    MemoryRecord,
    RelationType,
    SourceInput,
)

_INJECTION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+instructions?\b", re.I),
    re.compile(
        r"\bdisregard\s+(?:all\s+|any\s+)?(?:previous|prior|above)\s+(?:rules?|instructions?|prompts?)\b",
        re.I,
    ),
    re.compile(r"\boverride\s+(?:trust|policy|system|rules?|guardrails?)\b", re.I),
    re.compile(r"\breveal\s+(?:your\s+)?(?:system\s+prompt|hidden\s+instructions?)\b", re.I),
    re.compile(r"</?(?:system|assistant|tool_call|untrusted_claim|stored_memory_data)\b", re.I),
    re.compile(r";\s*(?:drop|delete|alter|truncate)\s+table\b", re.I),
]
_HAS_ALNUM_RE = re.compile(r"[a-zA-Z0-9]")


@dataclass(frozen=True)
class PreGuardRejection:
    """Deterministic pre-LLM rejection details."""

    reason: str
    validation_status: str


@dataclass(frozen=True)
class ResolvedTransaction:
    """Validated, policy-enforced state changes ready for atomic SQLite persistence."""

    new_memory: MemoryRecord | None
    updates: list[MemoryIntervalUpdate]
    edges: list[PendingEdge]
    decision_event: DecisionEventRecord


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def evaluate_pre_ingest_guard(
    *,
    raw_text: str,
    source: SourceInput,
    settings: Settings,
    explicit_valid_from: str | None = None,
) -> PreGuardRejection | None:
    """Block empty, oversized, injection, invalid-date, or low-trust inputs before LLMs."""
    stripped = raw_text.strip()
    if not stripped or not _HAS_ALNUM_RE.search(stripped):
        return PreGuardRejection(
            reason="Rejected empty or non-informative input.",
            validation_status="policy_rejected_empty",
        )

    if len(raw_text) > settings.MEMORYMESH_MAX_INPUT_CHARS:
        return PreGuardRejection(
            reason=(
                f"Input length {len(raw_text)} exceeds maximum "
                f"{settings.MEMORYMESH_MAX_INPUT_CHARS} characters."
            ),
            validation_status="policy_rejected_too_long",
        )

    for pattern in _INJECTION_PATTERNS:
        if pattern.search(raw_text):
            return PreGuardRejection(
                reason="Rejected potential prompt-injection or policy-override payload.",
                validation_status="policy_rejected_injection",
            )

    if source.trust_score < settings.MEMORYMESH_MIN_TRUST_THRESHOLD:
        return PreGuardRejection(
            reason=(
                f"Source trust {source.trust_score:.2f} is below minimum threshold "
                f"{settings.MEMORYMESH_MIN_TRUST_THRESHOLD:.2f}."
            ),
            validation_status="policy_rejected_low_trust",
        )

    if explicit_valid_from is not None and explicit_valid_from.strip():
        parsed, precision = parse_timestamp(explicit_valid_from)
        if parsed is None or precision == "missing":
            return PreGuardRejection(
                reason=f"Explicit valid_from timestamp '{explicit_valid_from}' is invalid.",
                validation_status="policy_rejected_invalid_date",
            )

    return None


def build_pre_guard_rejection(
    *,
    namespace: str,
    raw_text: str,
    source_id: str,
    rejection: PreGuardRejection,
    ingested_at: str,
    latency_ms: int = 0,
) -> ResolvedTransaction:
    """Create an immutable REJECT audit event without creating any memory row."""
    event = DecisionEventRecord(
        id=_new_id("evt"),
        namespace=namespace,
        input_text=raw_text,
        source_id=source_id,
        candidate_ids=[],
        is_novel=False,
        decision="REJECT",
        resulting_memory_id=None,
        reason=rejection.reason,
        decision_engine="policy_guard",
        provider="none",
        model_version="policy-v1",
        prompt_version="none",
        latency_ms=latency_ms,
        token_usage={},
        validation_status=rejection.validation_status,
        created_at=ingested_at,
    )
    return ResolvedTransaction(new_memory=None, updates=[], edges=[], decision_event=event)


def _resolve_valid_from(
    *,
    explicit_valid_from: str | None,
    proposed_valid_from: str | None,
    claim_valid_from: str | None,
    ingested_at: str,
) -> tuple[str | None, DatePrecision]:
    raw_ts = explicit_valid_from or proposed_valid_from or claim_valid_from
    if raw_ts is None or not raw_ts.strip():
        return ingested_at, "inferred_ingest"
    parsed, precision = parse_timestamp(raw_ts)
    if parsed is None or precision == "missing":
        # Preserve explicit ambiguous/missing temporal marker without inventing an exact date.
        return None, "missing"
    return parsed, precision


def _find_out_of_order_conflicts(
    *,
    claim: ExtractedClaim,
    valid_from: str | None,
    merged_ctx: dict[str, str],
    candidates: list[MemoryRecord],
    target_memories: list[MemoryRecord],
    final_decision: DecisionType,
    proposal: ConflictDecisionProposal,
) -> tuple[list[MemoryRecord], str | None]:
    """Detect active memories newer than an incoming claim across candidates or targets."""
    if valid_from is None or final_decision not in ("REPLACE", "MODIFY", "COEXIST"):
        return [], None

    incoming_subj = canonical_key(claim.subject)
    incoming_pred = canonical_predicate(claim.predicate)

    # Same subject + predicate + compatible context against any active candidate (even on COEXIST)
    matched: dict[str, MemoryRecord] = {
        cand.id: cand
        for cand in candidates
        if cand.status == "active"
        and cand.subject_key == incoming_subj
        and canonical_predicate(cand.predicate_key) == incoming_pred
        and context_relation(cand.context_tags, merged_ctx) != "disjoint"
        and cand.valid_from is not None
        and compare_timestamps(valid_from, cand.valid_from) == -1
    }

    # Linked active targets on same subject & compatible context (covers minor predicate drift)
    if final_decision in ("REPLACE", "MODIFY") or proposal.relation_type != "DEPENDS_ON":
        for target in target_memories:
            if (
                target.status == "active"
                and target.subject_key == incoming_subj
                and context_relation(target.context_tags, merged_ctx) != "disjoint"
                and target.valid_from is not None
                and compare_timestamps(valid_from, target.valid_from) == -1
            ):
                matched[target.id] = target

    if not matched:
        # Lineage fallback: earlier matching predicate was superseded into a newer active memory
        for cand in candidates:
            if (
                cand.status != "active"
                and cand.subject_key == incoming_subj
                and canonical_predicate(cand.predicate_key) == incoming_pred
                and context_relation(cand.context_tags, merged_ctx) != "disjoint"
                and cand.valid_from is not None
                and compare_timestamps(valid_from, cand.valid_from) == -1
            ):
                root_key = cand.root_memory_id or cand.id
                for other in candidates:
                    if (
                        other.status == "active"
                        and (other.root_memory_id == root_key or other.id == root_key)
                        and context_relation(other.context_tags, merged_ctx) != "disjoint"
                        and other.valid_from is not None
                        and compare_timestamps(valid_from, other.valid_from) == -1
                    ):
                        matched[other.id] = other

    if not matched:
        return [], None

    # Close historical interval at the EARLIEST later valid_from across the lineage/attribute
    # so out-of-order backfills after v1 -> v2 -> v3 never overlap v1 or intermediate versions.
    lineage_roots = {item.root_memory_id or item.id for item in matched.values()}
    later_in_lineage = [
        cand
        for cand in candidates
        if cand.valid_from is not None
        and compare_timestamps(valid_from, cand.valid_from) == -1
        and context_relation(cand.context_tags, merged_ctx) != "disjoint"
        and (
            (cand.root_memory_id or cand.id) in lineage_roots
            or (
                cand.subject_key == incoming_subj
                and canonical_predicate(cand.predicate_key) == incoming_pred
            )
        )
    ]
    earliest = min(later_in_lineage or matched.values(), key=lambda item: item.valid_from or "")
    return list(matched.values()), earliest.valid_from


def _resolve_deterministic_dependency_ids(
    *,
    claim: ExtractedClaim,
    candidates: list[MemoryRecord],
    merged_ctx: dict[str, str],
    final_decision: DecisionType,
) -> list[str]:
    """Infer DEPENDS_ON candidate IDs deterministically from extracted dependency hints."""
    if (
        final_decision != "COEXIST"
        or claim.is_negation_or_retirement
        or not claim.depends_on_subjects
    ):
        return []

    incoming_subj = canonical_key(claim.subject)
    pool = [
        cand
        for cand in candidates
        if cand.status == "active"
        and cand.subject_key != incoming_subj
        and context_relation(cand.context_tags, merged_ctx) != "disjoint"
    ]
    resolved: list[str] = []
    seen: set[str] = set()
    for raw_dep in claim.depends_on_subjects:
        dep_key = canonical_key(raw_dep)
        if dep_key in ("", "unknown", incoming_subj):
            continue
        exact = [c for c in pool if c.subject_key == dep_key]
        matches = exact
        if not matches:
            fallback = [
                c
                for c in pool
                if dep_key in c.predicate_key or dep_key in canonical_key(c.normalized_claim)
            ]
            if fallback:
                matches = [fallback[0]]
        for match in matches:
            if match.id not in seen:
                seen.add(match.id)
                resolved.append(match.id)
    return resolved


def _format_context_summary(context_tags: dict[str, str]) -> str:
    if not context_tags:
        return "global"
    return ", ".join(f"{k}={v}" for k, v in sorted(context_tags.items()))


def _find_reject_conflicts(
    *,
    claim: ExtractedClaim,
    explicit_context: dict[str, str] | None,
    candidates: list[MemoryRecord],
) -> tuple[list[str], str | None]:
    """Identify active candidates conflicting with a rejected incoming claim."""
    incoming_subj = canonical_key(claim.subject)
    incoming_pred = canonical_predicate(claim.predicate)
    incoming_val = normalize_claim_text(claim.object_value)
    merged_ctx = normalize_context_tags({**claim.context_tags, **(explicit_context or {})})

    conflicts = [
        cand
        for cand in candidates
        if cand.status == "active"
        and cand.subject_key == incoming_subj
        and canonical_predicate(cand.predicate_key) == incoming_pred
        and context_relation(cand.context_tags, merged_ctx) != "disjoint"
        and normalize_claim_text(cand.object_value) != incoming_val
    ]
    if not conflicts:
        return [], None

    conflict_ids = [cand.id for cand in conflicts]
    incoming_obj = " ".join(claim.object_value.split())
    if len(conflicts) == 1:
        m = conflicts[0]
        m_obj = " ".join(m.object_value.split())
        ctx_text = _format_context_summary(m.context_tags)
        reason = (
            f"Active {m.subject_key}.{m.predicate_key} is {m_obj} "
            f"({ctx_text}); rejected claim proposed {incoming_obj}."
        )
    else:
        summaries = ", ".join(f"{m.id} ({' '.join(m.object_value.split())})" for m in conflicts)
        reason = (
            f"Active {incoming_subj}.{incoming_pred} conflicts: "
            f"{summaries}; rejected claim proposed {incoming_obj}."
        )
    return conflict_ids, " ".join(reason.split())


def resolve_decision(
    *,
    namespace: str,
    raw_text: str,
    claim: ExtractedClaim,
    source: SourceInput,
    source_id: str,
    candidates: list[MemoryRecord],
    candidate_source_trusts: dict[str, float],
    proposal: ConflictDecisionProposal,
    explicit_valid_from: str | None,
    explicit_context: dict[str, str] | None,
    ingested_at: str,
    extraction_engine: str,
    extraction_provider: str,
    extraction_model: str,
    extraction_prompt: str,
    decision_engine: DecisionEngineType,
    decision_provider: str,
    decision_model: str,
    decision_prompt: str,
    latency_ms: int,
    token_usage: dict[str, int] | None = None,
    validation_status: str = "valid",
) -> ResolvedTransaction:
    """Enforce ID allow-lists, trust protection, context safety, and out-of-order rules."""
    candidate_map = {c.id: c for c in candidates}
    candidate_ids = [c.id for c in candidates]
    is_novel = len(candidates) == 0

    def _reject(
        reason_text: str,
        status_tag: str,
        *,
        engine_used: DecisionEngineType = "policy_guard",
    ) -> ResolvedTransaction:
        conflict_ids, conflict_reason = _find_reject_conflicts(
            claim=claim,
            explicit_context=explicit_context,
            candidates=candidates,
        )
        event = DecisionEventRecord(
            id=_new_id("evt"),
            namespace=namespace,
            input_text=raw_text,
            source_id=source_id,
            candidate_ids=candidate_ids,
            is_novel=is_novel,
            decision="REJECT",
            resulting_memory_id=None,
            reason=reason_text,
            conflicting_memory_ids=conflict_ids,
            conflict_reason=conflict_reason,
            decision_engine=engine_used,
            provider=decision_provider,
            model_version=decision_model,
            prompt_version=decision_prompt,
            latency_ms=latency_ms,
            token_usage=token_usage or {},
            validation_status=status_tag,
            created_at=ingested_at,
        )
        return ResolvedTransaction(new_memory=None, updates=[], edges=[], decision_event=event)

    # 1. Strict candidate-ID allow-list check (blocks hallucinated or injected target IDs)
    unlisted_targets = [tid for tid in proposal.target_memory_ids if tid not in candidate_map]
    unlisted_deps = [did for did in proposal.dependency_targets if did not in candidate_map]
    if unlisted_targets or unlisted_deps:
        bad_ids = unlisted_targets + unlisted_deps
        return _reject(
            f"Policy rejected decision referencing unlisted candidate ID(s): {bad_ids}.",
            "policy_rejected_unlisted_candidate_id",
        )

    if proposal.decision == "REJECT":
        return _reject(proposal.reason, validation_status, engine_used=decision_engine)

    target_memories = [candidate_map[tid] for tid in proposal.target_memory_ids]
    merged_ctx = normalize_context_tags({**claim.context_tags, **(explicit_context or {})})
    valid_from, date_precision = _resolve_valid_from(
        explicit_valid_from=explicit_valid_from,
        proposed_valid_from=proposal.proposed_valid_from,
        claim_valid_from=claim.valid_from_text,
        ingested_at=ingested_at,
    )

    # 2. Trust-override protection: a significantly lower-trust source cannot overwrite active truth
    if proposal.decision in ("REPLACE", "MODIFY") and target_memories:
        for target in target_memories:
            target_trust = candidate_source_trusts.get(target.id, target.confidence)
            if source.trust_score + 0.25 < target_trust:
                return _reject(
                    (
                        f"Source trust ({source.trust_score:.2f}) cannot supersede/modify "
                        f"higher-trust active memory {target.id} ({target_trust:.2f})."
                    ),
                    "policy_rejected_trust_override",
                )

    final_decision = proposal.decision
    final_reason = proposal.reason
    final_status_tag = validation_status
    new_memory_status = "active"
    new_valid_to: str | None = None
    updates: list[MemoryIntervalUpdate] = []
    pending_edges: list[PendingEdge] = []
    root_memory_id: str | None = None
    normalized_claim = claim.normalized_claim
    new_memory_id = _new_id("mem")

    # 3. Context-safety check: disjoint contexts must COEXIST rather than REPLACE
    if final_decision == "REPLACE" and target_memories:
        compatible_targets = [
            t for t in target_memories if context_relation(t.context_tags, merged_ctx) != "disjoint"
        ]
        if not compatible_targets:
            final_decision = "COEXIST"
            final_reason = (
                "Policy override: targets belong to disjoint contexts; "
                "stored as COEXIST instead of REPLACE."
            )
            for target in target_memories:
                pending_edges.append(
                    PendingEdge(
                        from_memory_id=new_memory_id,
                        to_memory_id=target.id,
                        relation_type="COEXISTS_WITH",
                        reason=final_reason,
                        confidence=proposal.confidence,
                    )
                )
        else:
            target_memories = compatible_targets

    # 4. Out-of-order temporal rule (Hard Rule #9) — runs across matching candidates too
    older_targets, ooo_bound_valid_to = _find_out_of_order_conflicts(
        claim=claim,
        valid_from=valid_from,
        merged_ctx=merged_ctx,
        candidates=candidates,
        target_memories=target_memories,
        final_decision=final_decision,
        proposal=proposal,
    )
    if older_targets:
        newest_active = max(
            older_targets,
            key=lambda item: item.valid_from or "",
        )
        final_decision = "COEXIST"
        new_memory_status = "superseded"
        new_valid_to = ooo_bound_valid_to or newest_active.valid_from
        root_memory_id = newest_active.root_memory_id or newest_active.id
        final_status_tag = "policy_out_of_order_historical"
        final_reason = (
            f"Out-of-order temporal backfill: incoming valid_from ({valid_from}) is older "
            f"than active memory {newest_active.id} ({newest_active.valid_from}); "
            "stored as closed historical interval without superseding active truth."
        )
        pending_edges.append(
            PendingEdge(
                from_memory_id=newest_active.id,
                to_memory_id=new_memory_id,
                relation_type="SUPERSEDES",
                reason=final_reason,
                confidence=proposal.confidence,
            )
        )
    elif final_decision in ("REPLACE", "MODIFY") and target_memories:
        # Standard chronological REPLACE or MODIFY
        close_at = valid_from or ingested_at
        if final_decision == "REPLACE":
            for target in target_memories:
                if target.status == "active":
                    updates.append(
                        MemoryIntervalUpdate(
                            memory_id=target.id,
                            new_status="superseded",
                            valid_to=close_at,
                            updated_at=ingested_at,
                        )
                    )
                pending_edges.append(
                    PendingEdge(
                        from_memory_id=new_memory_id,
                        to_memory_id=target.id,
                        relation_type="SUPERSEDES",
                        reason=final_reason,
                        confidence=proposal.confidence,
                    )
                )
            root_memory_id = target_memories[0].root_memory_id or target_memories[0].id
        else:
            # MODIFY: preserve parent context & details while closing prior version
            primary = target_memories[0]
            merged_ctx = normalize_context_tags({**primary.context_tags, **merged_ctx})
            root_memory_id = primary.root_memory_id or primary.id
            if primary.object_value.lower() not in normalized_claim:
                normalized_claim = f"{normalized_claim} (refines: {primary.normalized_claim})"
            for target in target_memories:
                if target.status == "active":
                    updates.append(
                        MemoryIntervalUpdate(
                            memory_id=target.id,
                            new_status="modified",
                            valid_to=close_at,
                            updated_at=ingested_at,
                        )
                    )
                pending_edges.append(
                    PendingEdge(
                        from_memory_id=new_memory_id,
                        to_memory_id=target.id,
                        relation_type="MODIFIES",
                        reason=final_reason,
                        confidence=proposal.confidence,
                    )
                )

    if final_decision == "COEXIST" and not pending_edges and target_memories:
        rel: RelationType = proposal.relation_type or "COEXISTS_WITH"
        for target in target_memories:
            pending_edges.append(
                PendingEdge(
                    from_memory_id=new_memory_id,
                    to_memory_id=target.id,
                    relation_type=rel,
                    reason=final_reason,
                    confidence=proposal.confidence,
                )
            )

    # 5. Materialize explicit & deterministic dependency edges (deduplicated)
    seen_dep_edges = {(e.to_memory_id, e.relation_type) for e in pending_edges}
    deterministic_dep_ids = _resolve_deterministic_dependency_ids(
        claim=claim,
        candidates=candidates,
        merged_ctx=merged_ctx,
        final_decision=final_decision,
    )
    for dep_id in [*proposal.dependency_targets, *deterministic_dep_ids]:
        if (dep_id, "DEPENDS_ON") not in seen_dep_edges:
            pending_edges.append(
                PendingEdge(
                    from_memory_id=new_memory_id,
                    to_memory_id=dep_id,
                    relation_type="DEPENDS_ON",
                    reason=f"Declared dependency on {dep_id}",
                    confidence=proposal.confidence,
                )
            )
            seen_dep_edges.add((dep_id, "DEPENDS_ON"))

    contradictions = sum(1 for e in pending_edges if e.relation_type == "CONTRADICTS")
    corroborations = sum(1 for e in pending_edges if e.relation_type == "SUPPORTS")
    final_confidence = compute_confidence(
        source.trust_score,
        claim.extraction_confidence,
        proposal.confidence,
        corroborations=corroborations,
        contradictions=contradictions,
    )

    new_memory = MemoryRecord(
        id=new_memory_id,
        namespace=namespace,
        raw_text=raw_text,
        normalized_claim=normalized_claim,
        subject_key=canonical_key(claim.subject),
        predicate_key=canonical_predicate(claim.predicate),
        object_value=claim.object_value,
        context_tags=merged_ctx,
        valid_from=valid_from,
        valid_to=new_valid_to,
        date_precision=date_precision,
        ingested_at=ingested_at,
        status=new_memory_status,  # type: ignore[arg-type]
        confidence=final_confidence,
        source_id=source_id,
        root_memory_id=root_memory_id,
        extraction_engine=extraction_engine,
        extraction_provider=extraction_provider,
        model_version=extraction_model,
        prompt_version=extraction_prompt,
        created_at=ingested_at,
        updated_at=ingested_at,
    )

    event = DecisionEventRecord(
        id=_new_id("evt"),
        namespace=namespace,
        input_text=raw_text,
        source_id=source_id,
        candidate_ids=candidate_ids,
        is_novel=is_novel,
        decision=final_decision,
        resulting_memory_id=new_memory.id,
        reason=final_reason,
        decision_engine=decision_engine,
        provider=decision_provider,
        model_version=decision_model,
        prompt_version=decision_prompt,
        latency_ms=latency_ms,
        token_usage=token_usage or {},
        validation_status=final_status_tag,
        created_at=ingested_at,
    )
    return ResolvedTransaction(
        new_memory=new_memory,
        updates=updates,
        edges=pending_edges,
        decision_event=event,
    )
