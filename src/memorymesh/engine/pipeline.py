"""End-to-end MemoryMesh ingestion pipeline."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from memorymesh.config import Settings, get_settings
from memorymesh.db.store import MemoryStore
from memorymesh.engine.policy import (
    build_pre_guard_rejection,
    evaluate_pre_ingest_guard,
    resolve_decision,
)
from memorymesh.engine.rules import RuleDecider, RuleExtractor
from memorymesh.normalize import canonical_key, canonical_predicate, utc_now_iso
from memorymesh.schemas import (
    ConflictDecisionProposal,
    DecisionEngineType,
    ExtractedClaim,
    IngestRequest,
    IngestResponse,
    MemoryRecord,
    SourceInput,
)

if TYPE_CHECKING:
    from memorymesh.llm.gateway import LLMGateway


@dataclass(frozen=True)
class ExtractionOutput:
    """Extraction result bundled with provenance metadata."""

    claim: ExtractedClaim
    engine: str
    provider: str
    model_version: str
    prompt_version: str
    token_usage: dict[str, int]
    latency_ms: int = 0
    failover_notices: tuple[str, ...] = ()


@dataclass(frozen=True)
class DecisionOutput:
    """Decision proposal bundled with provenance metadata."""

    proposal: ConflictDecisionProposal
    engine: DecisionEngineType
    provider: str
    model_version: str
    prompt_version: str
    token_usage: dict[str, int]
    latency_ms: int = 0
    validation_status: str = "valid"
    failover_notices: tuple[str, ...] = ()


class ClaimExtractor(Protocol):
    """Protocol implemented by RuleExtractor and LLM-backed extractors."""

    def extract_with_meta(
        self,
        text: str,
        *,
        explicit_valid_from: str | None = None,
        explicit_context: dict[str, str] | None = None,
    ) -> ExtractionOutput:
        """Extract structured claim plus engine/provider metadata."""
        ...


class ConflictDecider(Protocol):
    """Protocol implemented by RuleDecider, LLM deciders, or test fakes."""

    def decide_with_meta(
        self,
        *,
        raw_text: str,
        claim: ExtractedClaim,
        source: SourceInput,
        candidates: list[MemoryRecord],
    ) -> DecisionOutput:
        """Propose a conflict resolution decision plus engine/provider metadata."""
        ...


class DefaultRuleExtractorAdapter:
    """Adapter exposing RuleExtractor through the ClaimExtractor protocol."""

    def __init__(self, rule_extractor: RuleExtractor | None = None) -> None:
        self._impl = rule_extractor or RuleExtractor()

    def extract_with_meta(
        self,
        text: str,
        *,
        explicit_valid_from: str | None = None,
        explicit_context: dict[str, str] | None = None,
    ) -> ExtractionOutput:
        claim = self._impl.extract(
            text,
            explicit_valid_from=explicit_valid_from,
            explicit_context=explicit_context,
        )
        return ExtractionOutput(
            claim=claim,
            engine=self._impl.engine_name,
            provider=self._impl.provider_name,
            model_version=self._impl.model_version,
            prompt_version=self._impl.prompt_version,
            token_usage={},
        )


class DefaultRuleDeciderAdapter:
    """Adapter exposing RuleDecider through the ConflictDecider protocol."""

    def __init__(self, *, engine_name: DecisionEngineType = "rule_baseline") -> None:
        self._engine: DecisionEngineType = engine_name
        self._impl = RuleDecider(engine_name=engine_name)

    def decide_with_meta(
        self,
        *,
        raw_text: str,
        claim: ExtractedClaim,
        source: SourceInput,
        candidates: list[MemoryRecord],
    ) -> DecisionOutput:
        proposal = self._impl.decide(
            raw_text=raw_text,
            claim=claim,
            source=source,
            candidates=candidates,
        )
        return DecisionOutput(
            proposal=proposal,
            engine=self._engine,
            provider=self._impl.provider_name,
            model_version=self._impl.model_version,
            prompt_version=self._impl.prompt_version,
            token_usage={},
            validation_status="valid",
        )


class MemoryPipeline:
    """Orchestrates guard -> extract -> retrieve candidates -> decide -> resolve -> store."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        settings: Settings | None = None,
        gateway: LLMGateway | None = None,
        extractor: ClaimExtractor | None = None,
        decider: ConflictDecider | None = None,
    ) -> None:
        self.store = store
        self.settings = settings or get_settings()
        self.gateway = gateway
        if extractor is not None:
            self.extractor: ClaimExtractor = extractor
        elif gateway is not None:
            self.extractor = gateway
        else:
            self.extractor = DefaultRuleExtractorAdapter()

        if decider is not None:
            self.decider: ConflictDecider = decider
        elif gateway is not None:
            self.decider = gateway
        else:
            self.decider = DefaultRuleDeciderAdapter()

    @classmethod
    def from_settings(
        cls,
        store: MemoryStore,
        *,
        settings: Settings | None = None,
        engine: Literal["rule_baseline", "llm"] = "llm",
        preferred_provider: str | None = None,
        allow_failover: bool = True,
        runs_dir: Path | str | None = None,
        run_id: str | None = None,
    ) -> MemoryPipeline:
        """Construct a pipeline configured for either deterministic rules or LLMGateway."""
        resolved_settings = settings or get_settings()
        if engine == "rule_baseline":
            return cls(store, settings=resolved_settings)
        from memorymesh.llm.gateway import LLMGateway

        gateway = LLMGateway(
            settings=resolved_settings,
            preferred_provider=preferred_provider,
            allow_failover=allow_failover,
            runs_dir=runs_dir,
            run_id=run_id,
        )
        return cls(store, settings=resolved_settings, gateway=gateway)

    def ingest(
        self,
        request: IngestRequest,
        *,
        ingested_at: str | None = None,
        case_id: str | None = None,
        sequence_id: str | None = None,
    ) -> IngestResponse:
        """Process a single incoming statement end-to-end inside an ACID SQLite write."""
        start_ns = time.perf_counter_ns()
        ts = ingested_at or utc_now_iso()
        source_record = self.store.ensure_source(request.source, created_at=ts)

        if request.mirror_naive and request.text.strip():
            self.store.append_naive_memory(
                namespace=request.namespace,
                raw_text=request.text,
                source_id=source_record.id,
                ingested_at=ts,
            )

        pre_rejection = evaluate_pre_ingest_guard(
            raw_text=request.text,
            source=request.source,
            settings=self.settings,
            explicit_valid_from=request.valid_from,
        )
        if pre_rejection is not None:
            latency_ms = max(0, int((time.perf_counter_ns() - start_ns) / 1_000_000))
            plan = build_pre_guard_rejection(
                namespace=request.namespace,
                raw_text=request.text,
                source_id=source_record.id,
                rejection=pre_rejection,
                ingested_at=ts,
                latency_ms=latency_ms,
            )
            return self.store.apply_decision_transaction(
                namespace=request.namespace,
                new_memory=plan.new_memory,
                updates=plan.updates,
                edges=plan.edges,
                decision_event=plan.decision_event,
            )

        if self.gateway is not None and self.extractor is self.gateway:
            ext_out = self.gateway.extract_with_meta(
                request.text,
                explicit_valid_from=request.valid_from,
                explicit_context=request.context_tags,
                case_id=case_id,
                sequence_id=sequence_id,
            )
        else:
            ext_out = self.extractor.extract_with_meta(
                request.text,
                explicit_valid_from=request.valid_from,
                explicit_context=request.context_tags,
            )
        claim = ext_out.claim

        pred_key = canonical_predicate(claim.predicate)
        candidates = self.store.find_candidates(
            namespace=request.namespace,
            subject_key=canonical_key(claim.subject),
            query_text=(
                f"{claim.subject} {claim.predicate} {pred_key} {claim.object_value} {request.text}"
            ),
            limit=self.settings.MEMORYMESH_MAX_CANDIDATES,
            include_inactive=True,
        )
        if claim.depends_on_subjects and not claim.is_negation_or_retirement:
            existing_ids = {c.id for c in candidates}
            for dep_subj in claim.depends_on_subjects:
                dep_key = canonical_key(dep_subj)
                if dep_key in ("", "unknown", canonical_key(claim.subject)):
                    continue
                dep_matches = self.store.find_candidates(
                    namespace=request.namespace,
                    subject_key=dep_key,
                    query_text=dep_subj,
                    limit=3,
                    include_inactive=False,
                )
                for dm in dep_matches:
                    if dm.id not in existing_ids:
                        candidates.append(dm)
                        existing_ids.add(dm.id)
        src_trust_by_src_id = self.store.get_source_trusts([c.source_id for c in candidates])
        candidate_source_trusts = {
            c.id: src_trust_by_src_id.get(c.source_id, c.confidence) for c in candidates
        }

        if self.gateway is not None and self.decider is self.gateway:
            dec_out = self.gateway.decide_with_meta(
                raw_text=request.text,
                claim=claim,
                source=request.source,
                candidates=candidates,
                case_id=case_id,
                sequence_id=sequence_id,
            )
        else:
            dec_out = self.decider.decide_with_meta(
                raw_text=request.text,
                claim=claim,
                source=request.source,
                candidates=candidates,
            )

        merged_tokens: dict[str, int] = {}
        for k, v in ext_out.token_usage.items():
            merged_tokens[k] = merged_tokens.get(k, 0) + v
        for k, v in dec_out.token_usage.items():
            merged_tokens[k] = merged_tokens.get(k, 0) + v

        latency_ms = max(0, int((time.perf_counter_ns() - start_ns) / 1_000_000))
        plan = resolve_decision(
            namespace=request.namespace,
            raw_text=request.text,
            claim=claim,
            source=request.source,
            source_id=source_record.id,
            candidates=candidates,
            candidate_source_trusts=candidate_source_trusts,
            proposal=dec_out.proposal,
            explicit_valid_from=request.valid_from,
            explicit_context=request.context_tags,
            ingested_at=ts,
            extraction_engine=ext_out.engine,
            extraction_provider=ext_out.provider,
            extraction_model=ext_out.model_version,
            extraction_prompt=ext_out.prompt_version,
            decision_engine=dec_out.engine,
            decision_provider=dec_out.provider,
            decision_model=dec_out.model_version,
            decision_prompt=dec_out.prompt_version,
            latency_ms=latency_ms,
            token_usage=merged_tokens,
            validation_status=dec_out.validation_status,
        )

        raw_notices = list(dict.fromkeys([*ext_out.failover_notices, *dec_out.failover_notices]))
        failed_providers = {
            n.split(" ", 2)[1]
            for n in ext_out.failover_notices
            if n.startswith("Provider ") and " failed (" in n
        }
        merged_notices = [
            n
            for n in raw_notices
            if not (
                n.startswith("Provider ")
                and " skipped (cooldown)," in n
                and n.split(" ", 2)[1] in failed_providers
            )
        ]
        response = self.store.apply_decision_transaction(
            namespace=request.namespace,
            new_memory=plan.new_memory,
            updates=plan.updates,
            edges=plan.edges,
            decision_event=plan.decision_event,
        )
        if merged_notices:
            return response.model_copy(update={"failover_notices": merged_notices})
        return response

    def ingest_text(
        self,
        text: str,
        *,
        namespace: str = "default",
        source: SourceInput | None = None,
        valid_from: str | None = None,
        context_tags: dict[str, str] | None = None,
        ingested_at: str | None = None,
        mirror_naive: bool = True,
        case_id: str | None = None,
        sequence_id: str | None = None,
    ) -> IngestResponse:
        """Convenience wrapper for direct string ingestion in tests and eval scripts."""
        req = IngestRequest.model_construct(
            text=text,
            namespace=namespace,
            source=source
            or SourceInput(name="user_input", source_type="user_direct", trust_score=0.85),
            valid_from=valid_from,
            context_tags=context_tags or {},
            mirror_naive=mirror_naive,
        )
        return self.ingest(
            req,
            ingested_at=ingested_at,
            case_id=case_id,
            sequence_id=sequence_id,
        )
