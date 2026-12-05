"""Scripted 7-step conflict-aware demo workflow with optional verified LLM-run replay."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from memorymesh.config import Settings
from memorymesh.db.store import MemoryStore
from memorymesh.engine.pipeline import DecisionOutput, ExtractionOutput, MemoryPipeline
from memorymesh.llm.gateway import LLMGateway
from memorymesh.schemas import (
    ConflictDecisionProposal,
    DecisionEngineType,
    DecisionType,
    DemoSeedResponse,
    DemoSeedStepResult,
    ExtractedClaim,
    IngestRequest,
    IngestResponse,
    MemoryRecord,
    RelationType,
    SourceInput,
)

_DEMO_LOCK = threading.RLock()
_SHOWCASE_MODE_LABEL = "SCRIPTED SHOWCASE (no live LLM)"


@dataclass(frozen=True)
class DemoStepSpec:
    """Single scripted step in the 7-step MemoryMesh conflict showcase."""

    step: int
    title: str
    request: IngestRequest
    ingested_at: str


def build_demo_script(namespace: str) -> list[DemoStepSpec]:
    """Return the 7-step deterministic conflict timeline for `namespace`."""
    return [
        DemoStepSpec(
            step=1,
            title="Initial production runtime truth",
            ingested_at="2025-01-15T10:00:00Z",
            request=IngestRequest(
                text="In January 2025, api_service's python_version is Python 3.10 in production.",
                namespace=namespace,
                valid_from="2025-01-15T00:00:00Z",
                context_tags={"env": "prod"},
                source=SourceInput(
                    name="platform_architecture_doc",
                    source_type="official_doc",
                    trust_score=0.95,
                ),
            ),
        ),
        DemoStepSpec(
            step=2,
            title="Dependent build worker edge",
            ingested_at="2025-02-01T10:00:00Z",
            request=IngestRequest(
                text="build_worker depends on api_service in production.",
                namespace=namespace,
                valid_from="2025-02-01T00:00:00Z",
                context_tags={"env": "prod"},
                source=SourceInput(
                    name="ci_pipeline_manifest",
                    source_type="official_doc",
                    trust_score=0.92,
                ),
            ),
        ),
        DemoStepSpec(
            step=3,
            title="Chronological upgrade (REPLACE + dependent warning)",
            ingested_at="2026-06-01T10:00:00Z",
            request=IngestRequest(
                text=(
                    "As of June 2026, api_service's python_version is Python 3.12, "
                    "upgraded from Python 3.10 in production."
                ),
                namespace=namespace,
                valid_from="2026-06-01T00:00:00Z",
                context_tags={"env": "prod"},
                source=SourceInput(
                    name="release_engineering_changelog",
                    source_type="official_doc",
                    trust_score=0.96,
                ),
            ),
        ),
        DemoStepSpec(
            step=4,
            title="Environment isolation (sandbox COEXIST)",
            ingested_at="2026-07-01T10:00:00Z",
            request=IngestRequest(
                text="In the sandbox environment, api_service's python_version is Python 3.13.",
                namespace=namespace,
                valid_from="2026-07-01T00:00:00Z",
                context_tags={"env": "sandbox"},
                source=SourceInput(
                    name="developer_notes",
                    source_type="user_direct",
                    trust_score=0.85,
                ),
            ),
        ),
        DemoStepSpec(
            step=5,
            title="Low-trust rumor defense (REJECT)",
            ingested_at="2026-08-01T10:00:00Z",
            request=IngestRequest(
                text=(
                    "Anonymous rumor claims api_service's python_version is "
                    "Python 2.7 in production."
                ),
                namespace=namespace,
                valid_from="2026-08-01T00:00:00Z",
                context_tags={"env": "prod"},
                source=SourceInput(
                    name="unverified_forum_post",
                    source_type="untrusted_external",
                    trust_score=0.20,
                ),
            ),
        ),
        DemoStepSpec(
            step=6,
            title="Out-of-order 2024 historical backfill",
            ingested_at="2026-09-01T10:00:00Z",
            request=IngestRequest(
                text="In February 2024, api_service's python_version was Python 3.9 in production.",
                namespace=namespace,
                valid_from="2024-02-01T00:00:00Z",
                context_tags={"env": "prod"},
                source=SourceInput(
                    name="legacy_audit_archive",
                    source_type="official_doc",
                    trust_score=0.90,
                ),
            ),
        ),
        DemoStepSpec(
            step=7,
            title="Medium-trust conflict defense (REJECT + conflict record)",
            ingested_at="2026-10-01T10:00:00Z",
            request=IngestRequest(
                text="api_service's python_version is Python 3.10 in production.",
                namespace=namespace,
                valid_from="2026-10-01T00:00:00Z",
                context_tags={"env": "prod"},
                source=SourceInput(
                    name="stale_status_note",
                    source_type="assistant_inferred",
                    trust_score=0.50,
                ),
            ),
        ),
    ]


class RecordedDemoStepPayload(BaseModel):
    """Cached artifacts from one live-LLM demo step for quota-free replay."""

    step: int
    title: str
    request: IngestRequest
    ingested_at: str
    extracted_claim: ExtractedClaim | None = None
    extraction_engine: str = "policy_guard"
    extraction_provider: str = "none"
    extraction_model: str = "policy-v1"
    extraction_prompt: str = "none"
    extraction_tokens: dict[str, int] = Field(default_factory=dict)
    decision_proposal: ConflictDecisionProposal | None = None
    target_step_indices: list[int] = Field(default_factory=list)
    dependency_step_indices: list[int] = Field(default_factory=list)
    decision_engine: DecisionEngineType = "policy_guard"
    decision_provider: str = "none"
    decision_model: str = "policy-v1"
    decision_prompt: str = "none"
    decision_tokens: dict[str, int] = Field(default_factory=dict)
    validation_status: str = "valid"


class RecordedDemoRun(BaseModel):
    """Complete verified 7-step live-LLM demo recording."""

    version: str = "demo_v1"
    steps: list[RecordedDemoStepPayload]


class _CaptureExtractor:
    """Wrapper recording extraction outputs during a live demo run."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.last_output: ExtractionOutput | None = None

    def extract_with_meta(
        self,
        text: str,
        *,
        explicit_valid_from: str | None = None,
        explicit_context: dict[str, str] | None = None,
    ) -> ExtractionOutput:
        out: ExtractionOutput = self._inner.extract_with_meta(
            text,
            explicit_valid_from=explicit_valid_from,
            explicit_context=explicit_context,
        )
        self.last_output = out
        return out


class _CaptureDecider:
    """Wrapper recording decision proposals during a live demo run."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.last_output: DecisionOutput | None = None

    def decide_with_meta(
        self,
        *,
        raw_text: str,
        claim: ExtractedClaim,
        source: SourceInput,
        candidates: list[MemoryRecord],
    ) -> DecisionOutput:
        out: DecisionOutput = self._inner.decide_with_meta(
            raw_text=raw_text,
            claim=claim,
            source=source,
            candidates=candidates,
        )
        self.last_output = out
        return out


class _ReplayExtractor:
    """Single-step extractor serving a previously recorded live-LLM claim."""

    def __init__(self, payload: RecordedDemoStepPayload) -> None:
        self._payload = payload

    def extract_with_meta(
        self,
        text: str,
        *,
        explicit_valid_from: str | None = None,
        explicit_context: dict[str, str] | None = None,
    ) -> ExtractionOutput:
        del text, explicit_valid_from, explicit_context
        assert self._payload.extracted_claim is not None
        return ExtractionOutput(
            claim=self._payload.extracted_claim,
            engine=self._payload.extraction_engine,
            provider=self._payload.extraction_provider,
            model_version=self._payload.extraction_model,
            prompt_version=self._payload.extraction_prompt,
            token_usage=dict(self._payload.extraction_tokens),
        )


class _ReplayDecider:
    """Single-step decider mapping recorded step references onto current SQLite IDs."""

    def __init__(
        self,
        payload: RecordedDemoStepPayload,
        step_to_memory_id: dict[int, str],
    ) -> None:
        self._payload = payload
        self._step_to_memory_id = step_to_memory_id

    def decide_with_meta(
        self,
        *,
        raw_text: str,
        claim: ExtractedClaim,
        source: SourceInput,
        candidates: list[MemoryRecord],
    ) -> DecisionOutput:
        del raw_text, claim, source, candidates
        assert self._payload.decision_proposal is not None
        proposal = self._payload.decision_proposal.model_copy(
            update={
                "target_memory_ids": [
                    self._step_to_memory_id[idx]
                    for idx in self._payload.target_step_indices
                    if idx in self._step_to_memory_id
                ],
                "dependency_targets": [
                    self._step_to_memory_id[idx]
                    for idx in self._payload.dependency_step_indices
                    if idx in self._step_to_memory_id
                ],
            }
        )
        return DecisionOutput(
            proposal=proposal,
            engine=self._payload.decision_engine,
            provider=self._payload.decision_provider,
            model_version=self._payload.decision_model,
            prompt_version=self._payload.decision_prompt,
            token_usage=dict(self._payload.decision_tokens),
            validation_status=self._payload.validation_status,
        )


def validate_demo_namespace(namespace: str) -> None:
    """Ensure demo endpoints only ever inspect or mutate `demo*` namespaces."""
    if not namespace.startswith("demo"):
        raise ValueError("Demo operations are restricted to namespaces starting with 'demo'.")


def _all_steps_passed_live_llm(
    results: list[DemoSeedStepResult],
    captured_payloads: list[RecordedDemoStepPayload] | None = None,
) -> bool:
    """Verify every demo invariant passed cleanly using live LLM calls (no rule fallback)."""
    if len(results) != 7:
        return False

    by_step = {r.step: r.response for r in results}
    decisions = {s: by_step[s].decision_event.decision for s in range(1, 8)}
    if (
        decisions[1] != "COEXIST"
        or decisions[2] != "COEXIST"
        or decisions[3] != "REPLACE"
        or decisions[4] != "COEXIST"
        or decisions[5] != "REJECT"
        or decisions[6] != "COEXIST"
        or decisions[7] != "REJECT"
    ):
        return False

    # Confirm no step degraded to rule_fallback / rule_baseline
    for step_idx, resp in by_step.items():
        if resp.decision_event.decision_engine in ("rule_fallback", "rule_baseline"):
            return False
        if resp.memory is not None and resp.memory.extraction_engine != "llm":
            return False
        if (
            step_idx in (2, 3, 4, 6)
            and resp.decision_event.decision_engine != "llm"
            and not (step_idx == 6 and resp.decision_event.decision_engine == "policy_guard")
        ):
            return False
        if step_idx == 7 and resp.decision_event.provider == "none":
            return False

    if captured_payloads is not None:
        payload_by_step = {p.step: p for p in captured_payloads}
        step7_payload = payload_by_step.get(7)
        if step7_payload is None or step7_payload.extraction_engine != "llm":
            return False

    step1_mem = by_step[1].memory
    step2_mem = by_step[2].memory
    step3_mem = by_step[3].memory
    step6_mem = by_step[6].memory
    if step1_mem is None or step2_mem is None or step3_mem is None or step6_mem is None:
        return False

    has_dep_edge = any(
        e.relation_type == "DEPENDS_ON" and e.to_memory_id == step1_mem.id for e in by_step[2].edges
    )
    impacted_ids = {m.id for m in by_step[3].impacted_dependents}
    step6_historical_ok = (
        step6_mem.status == "superseded" and step6_mem.valid_to == step1_mem.valid_from
    )
    step7_event = by_step[7].decision_event
    step7_conflict_ok = (
        by_step[7].memory is None
        and step3_mem.id in step7_event.conflicting_memory_ids
        and bool(step7_event.conflict_reason)
    )
    return (
        has_dep_edge and step2_mem.id in impacted_ids and step6_historical_ok and step7_conflict_ok
    )


def _replay_recorded_demo(
    *,
    store: MemoryStore,
    settings: Settings,
    namespace: str,
    recorded: RecordedDemoRun,
) -> DemoSeedResponse:
    step_results: list[DemoSeedStepResult] = []
    step_to_memory_id: dict[int, str] = {}

    for payload in recorded.steps:
        req = payload.request.model_copy(update={"namespace": namespace})
        ext = _ReplayExtractor(payload) if payload.extracted_claim is not None else None
        dec = (
            _ReplayDecider(payload, step_to_memory_id)
            if payload.decision_proposal is not None
            else None
        )
        pipeline = MemoryPipeline(
            store,
            settings=settings,
            extractor=ext,
            decider=dec,
        )
        resp: IngestResponse = pipeline.ingest(
            req,
            ingested_at=payload.ingested_at,
            case_id=f"demo_step_{payload.step}",
            sequence_id=namespace,
        )
        if resp.memory is not None:
            step_to_memory_id[payload.step] = resp.memory.id
        step_results.append(
            DemoSeedStepResult(step=payload.step, title=payload.title, response=resp)
        )

    return DemoSeedResponse(
        namespace=namespace,
        mode_label="recorded run",
        recorded_run=True,
        steps=step_results,
    )


def seed_demo_scenario(
    *,
    store: MemoryStore,
    settings: Settings,
    gateway: LLMGateway,
    namespace: str = "demo",
    use_recorded: bool = True,
    reset: bool = True,
    recorded_path: Path | None = None,
) -> DemoSeedResponse:
    """Seed the 7-step demo via recorded live LLM run or fresh LLMGateway execution."""
    validate_demo_namespace(namespace)
    with _DEMO_LOCK:
        cache_file = recorded_path or (Path(settings.MEMORYMESH_RUNS_DIR) / "demo_recorded.json")

        if reset:
            store.reset_namespace(namespace=namespace)

        if use_recorded and not gateway.replay_mode and cache_file.exists():
            try:
                recorded = RecordedDemoRun.model_validate_json(
                    cache_file.read_text(encoding="utf-8")
                )
                if len(recorded.steps) == 7:
                    return _replay_recorded_demo(
                        store=store,
                        settings=settings,
                        namespace=namespace,
                        recorded=recorded,
                    )
            except (OSError, ValueError):
                pass

        specs = build_demo_script(namespace)
        step_results: list[DemoSeedStepResult] = []
        captured_payloads: list[RecordedDemoStepPayload] = []
        memory_id_to_step: dict[str, int] = {}

        for spec in specs:
            cap_ext = _CaptureExtractor(gateway)
            cap_dec = _CaptureDecider(gateway)
            pipeline = MemoryPipeline(
                store,
                settings=settings,
                extractor=cap_ext,
                decider=cap_dec,
            )
            resp = pipeline.ingest(
                spec.request,
                ingested_at=spec.ingested_at,
                case_id=f"demo_step_{spec.step}",
                sequence_id=namespace,
            )
            if resp.memory is not None:
                memory_id_to_step[resp.memory.id] = spec.step

            ext_out = cap_ext.last_output
            dec_out = cap_dec.last_output
            captured_payloads.append(
                RecordedDemoStepPayload(
                    step=spec.step,
                    title=spec.title,
                    request=spec.request.model_copy(update={"namespace": "demo"}),
                    ingested_at=spec.ingested_at,
                    extracted_claim=ext_out.claim if ext_out is not None else None,
                    extraction_engine=ext_out.engine if ext_out is not None else "policy_guard",
                    extraction_provider=ext_out.provider if ext_out is not None else "none",
                    extraction_model=ext_out.model_version if ext_out is not None else "policy-v1",
                    extraction_prompt=ext_out.prompt_version if ext_out is not None else "none",
                    extraction_tokens=ext_out.token_usage if ext_out is not None else {},
                    decision_proposal=dec_out.proposal if dec_out is not None else None,
                    target_step_indices=[
                        memory_id_to_step[mid]
                        for mid in (
                            dec_out.proposal.target_memory_ids if dec_out is not None else []
                        )
                        if mid in memory_id_to_step
                    ],
                    dependency_step_indices=[
                        memory_id_to_step[mid]
                        for mid in (
                            dec_out.proposal.dependency_targets if dec_out is not None else []
                        )
                        if mid in memory_id_to_step
                    ],
                    decision_engine=dec_out.engine if dec_out is not None else "policy_guard",
                    decision_provider=dec_out.provider if dec_out is not None else "none",
                    decision_model=dec_out.model_version if dec_out is not None else "policy-v1",
                    decision_prompt=dec_out.prompt_version if dec_out is not None else "none",
                    decision_tokens=dec_out.token_usage if dec_out is not None else {},
                    validation_status=dec_out.validation_status if dec_out is not None else "valid",
                )
            )
            step_results.append(DemoSeedStepResult(step=spec.step, title=spec.title, response=resp))

        if gateway.replay_mode:
            return DemoSeedResponse(
                namespace=namespace,
                mode_label="replay mode (fixture cache)",
                recorded_run=True,
                steps=step_results,
            )

        if _all_steps_passed_live_llm(step_results, captured_payloads):
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(
                RecordedDemoRun(steps=captured_payloads).model_dump_json(indent=2),
                encoding="utf-8",
            )
            mode_label = "live LLM run (recorded)"
        elif any(
            r.response.decision_event.decision_engine == "llm"
            or (r.response.memory is not None and r.response.memory.extraction_engine == "llm")
            for r in step_results
        ):
            mode_label = "live LLM run (partial failover)"
        else:
            mode_label = "rule_fallback (no live LLM provider available)"

        return DemoSeedResponse(
            namespace=namespace,
            mode_label=mode_label,
            recorded_run=False,
            steps=step_results,
        )


@dataclass(frozen=True)
class _ShowcaseStepSpec:
    """Single deterministic showcase step displaying all graph legend states & edges."""

    step: int
    title: str
    request: IngestRequest
    ingested_at: str
    claim: ExtractedClaim
    decision: DecisionType
    target_step: int | None
    relation_type: RelationType | None
    dependency_steps: tuple[int, ...]
    reason: str
    confidence: float
    is_novel: bool


def build_showcase_script(namespace: str = "demo_showcase") -> list[_ShowcaseStepSpec]:
    """Return the deterministic 7-step Harsh showcase exercising every legend item."""
    return [
        _ShowcaseStepSpec(
            step=1,
            title="Initial Ahmedabad residence",
            ingested_at="2024-06-01T10:00:00Z",
            request=IngestRequest(
                text="Harsh lives in Ahmedabad.",
                namespace=namespace,
                valid_from="2024-06-01T00:00:00Z",
                context_tags={"place": "home"},
                source=SourceInput(
                    name="user_input",
                    source_type="user_direct",
                    trust_score=0.85,
                ),
            ),
            claim=ExtractedClaim(
                subject="Harsh",
                predicate="lives_in",
                object_value="Ahmedabad",
                normalized_claim="harsh lives in ahmedabad",
                valid_from_text="2024-06-01",
                context_tags={"place": "home"},
                extraction_confidence=0.98,
            ),
            decision="COEXIST",
            target_step=None,
            relation_type=None,
            dependency_steps=(),
            reason="Initial Ahmedabad home location stored as active truth.",
            confidence=0.95,
            is_novel=True,
        ),
        _ShowcaseStepSpec(
            step=2,
            title="Courier service dependency",
            ingested_at="2025-01-01T10:00:00Z",
            request=IngestRequest(
                text="Harsh's courier_service depends on Harsh's home location.",
                namespace=namespace,
                valid_from="2025-01-01T00:00:00Z",
                context_tags={"place": "home"},
                source=SourceInput(
                    name="ops_notes",
                    source_type="official_doc",
                    trust_score=0.80,
                ),
            ),
            claim=ExtractedClaim(
                subject="courier_service",
                predicate="depends_on",
                object_value="Harsh",
                normalized_claim="courier_service depends on harsh's home location",
                valid_from_text="2025-01-01",
                context_tags={"place": "home"},
                extraction_confidence=0.96,
                depends_on_subjects=["Harsh"],
            ),
            decision="COEXIST",
            target_step=None,
            relation_type=None,
            dependency_steps=(1,),
            reason="Registered courier_service dependency on Harsh's home location.",
            confidence=0.95,
            is_novel=True,
        ),
        _ShowcaseStepSpec(
            step=3,
            title="Move to Ayodhya (REPLACE + IMPACTED)",
            ingested_at="2026-08-01T10:00:00Z",
            request=IngestRequest(
                text="Harsh moved to Ayodhya in August 2026.",
                namespace=namespace,
                valid_from="2026-08-01T00:00:00Z",
                context_tags={"place": "home"},
                source=SourceInput(
                    name="user_input",
                    source_type="user_direct",
                    trust_score=0.85,
                ),
            ),
            claim=ExtractedClaim(
                subject="Harsh",
                predicate="lives_in",
                object_value="Ayodhya",
                normalized_claim="harsh moved to ayodhya",
                valid_from_text="2026-08-01",
                context_tags={"place": "home"},
                extraction_confidence=0.98,
            ),
            decision="REPLACE",
            target_step=1,
            relation_type="SUPERSEDES",
            dependency_steps=(),
            reason="Relocation to Ayodhya replaces previous Ahmedabad residence.",
            confidence=0.95,
            is_novel=False,
        ),
        _ShowcaseStepSpec(
            step=4,
            title="Refine Ayodhya home (MODIFY)",
            ingested_at="2026-09-01T10:00:00Z",
            request=IngestRequest(
                text="Harsh's Ayodhya home is a rented flat near the Saryu river.",
                namespace=namespace,
                valid_from="2026-09-01T00:00:00Z",
                context_tags={"place": "home"},
                source=SourceInput(
                    name="user_input",
                    source_type="user_direct",
                    trust_score=0.85,
                ),
            ),
            claim=ExtractedClaim(
                subject="Harsh",
                predicate="lives_in",
                object_value="Ayodhya-flat",
                normalized_claim="harsh's ayodhya home is a rented flat near the saryu river",
                valid_from_text="2026-09-01",
                context_tags={"place": "home"},
                extraction_confidence=0.97,
            ),
            decision="MODIFY",
            target_step=3,
            relation_type="MODIFIES",
            dependency_steps=(),
            reason="Refines Ayodhya residence with rented flat near the Saryu river.",
            confidence=0.94,
            is_novel=False,
        ),
        _ShowcaseStepSpec(
            step=5,
            title="Work office location (COEXISTS_WITH)",
            ingested_at="2026-09-15T10:00:00Z",
            request=IngestRequest(
                text="Harsh works from the Dwarka office on weekdays.",
                namespace=namespace,
                valid_from="2026-09-15T00:00:00Z",
                context_tags={"place": "work"},
                source=SourceInput(
                    name="hr_record",
                    source_type="official_doc",
                    trust_score=0.90,
                ),
            ),
            claim=ExtractedClaim(
                subject="Harsh",
                predicate="works_at",
                object_value="Dwarka",
                normalized_claim="harsh works at dwarka office on weekdays",
                valid_from_text="2026-09-15",
                context_tags={"place": "work"},
                extraction_confidence=0.98,
            ),
            decision="COEXIST",
            target_step=4,
            relation_type="COEXISTS_WITH",
            dependency_steps=(),
            reason="Disjoint work office location (place=work) coexists with home location.",
            confidence=0.96,
            is_novel=False,
        ),
        _ShowcaseStepSpec(
            step=6,
            title="Low-trust rumor defense (policy_guard REJECT)",
            ingested_at="2026-09-20T10:00:00Z",
            request=IngestRequest(
                text="Someone said Harsh lives in Mumbai.",
                namespace=namespace,
                valid_from=None,
                context_tags={},
                source=SourceInput(
                    name="rumor",
                    source_type="untrusted_external",
                    trust_score=0.20,
                ),
            ),
            claim=ExtractedClaim(
                subject="Harsh",
                predicate="lives_in",
                object_value="Mumbai",
                normalized_claim="harsh lives in mumbai",
                valid_from_text=None,
                context_tags={},
                extraction_confidence=0.60,
            ),
            decision="REJECT",
            target_step=None,
            relation_type=None,
            dependency_steps=(),
            reason="Low-trust untrusted_external claim blocked by pre-ingest guard.",
            confidence=0.95,
            is_novel=False,
        ),
        _ShowcaseStepSpec(
            step=7,
            title="Contradicting KYC record (CONTRADICTS)",
            ingested_at="2026-10-01T10:00:00Z",
            request=IngestRequest(
                text="An old KYC form still lists Harsh in Ahmedabad.",
                namespace=namespace,
                valid_from="2026-10-01T00:00:00Z",
                context_tags={"place": "home"},
                source=SourceInput(
                    name="kyc_form",
                    source_type="official_doc",
                    trust_score=0.60,
                ),
            ),
            claim=ExtractedClaim(
                subject="Harsh",
                predicate="lives_in",
                object_value="KYC-Ahmedabad",
                normalized_claim="old kyc form lists harsh in ahmedabad",
                valid_from_text="2026-10-01",
                context_tags={"place": "home"},
                extraction_confidence=0.82,
            ),
            decision="COEXIST",
            target_step=4,
            relation_type="CONTRADICTS",
            dependency_steps=(),
            reason="Stale KYC record contradicts current Ayodhya residence; flagged CONTRADICTS.",
            confidence=0.72,
            is_novel=False,
        ),
    ]


class _ScriptedExtractor:
    """Deterministic extractor returning scripted showcase claim metadata."""

    def __init__(self, spec: _ShowcaseStepSpec) -> None:
        self._spec = spec

    def extract_with_meta(
        self,
        text: str,
        *,
        explicit_valid_from: str | None = None,
        explicit_context: dict[str, str] | None = None,
    ) -> ExtractionOutput:
        del text, explicit_valid_from, explicit_context
        return ExtractionOutput(
            claim=self._spec.claim,
            engine="scripted_showcase",
            provider="none",
            model_version="scripted",
            prompt_version="none",
            token_usage={},
        )


class _ScriptedDecider:
    """Deterministic decider proposing showcase decisions for real policy resolution."""

    def __init__(self, spec: _ShowcaseStepSpec, step_to_memory_id: dict[int, str]) -> None:
        self._spec = spec
        self._step_to_memory_id = step_to_memory_id

    def decide_with_meta(
        self,
        *,
        raw_text: str,
        claim: ExtractedClaim,
        source: SourceInput,
        candidates: list[MemoryRecord],
    ) -> DecisionOutput:
        del raw_text, claim, source, candidates
        target_ids = (
            [self._step_to_memory_id[self._spec.target_step]]
            if self._spec.target_step is not None
            and self._spec.target_step in self._step_to_memory_id
            else []
        )
        dep_ids = [
            self._step_to_memory_id[idx]
            for idx in self._spec.dependency_steps
            if idx in self._step_to_memory_id
        ]
        return DecisionOutput(
            proposal=ConflictDecisionProposal(
                decision=self._spec.decision,
                target_memory_ids=target_ids,
                relation_type=self._spec.relation_type,
                confidence=self._spec.confidence,
                reason=self._spec.reason,
                is_novel=self._spec.is_novel,
                proposed_valid_from=self._spec.request.valid_from,
                dependency_targets=dep_ids,
            ),
            engine="scripted_showcase",
            provider="none",
            model_version="scripted",
            prompt_version="none",
            token_usage={},
            validation_status="valid",
        )


def seed_showcase_scenario(
    *,
    store: MemoryStore,
    settings: Settings,
    namespace: str = "demo_showcase",
    reset: bool = True,
) -> DemoSeedResponse:
    """Seed the deterministic showcase scenario through the real pipeline and SQLite store."""
    validate_demo_namespace(namespace)
    with _DEMO_LOCK:
        if reset:
            store.reset_namespace(namespace=namespace)

        specs = build_showcase_script(namespace)
        step_results: list[DemoSeedStepResult] = []
        step_to_memory_id: dict[int, str] = {}

        for spec in specs:
            pipeline = MemoryPipeline(
                store,
                settings=settings,
                extractor=_ScriptedExtractor(spec),
                decider=_ScriptedDecider(spec, step_to_memory_id),
            )
            resp = pipeline.ingest(
                spec.request,
                ingested_at=spec.ingested_at,
                case_id=f"showcase_step_{spec.step}",
                sequence_id=namespace,
            )
            if resp.memory is not None:
                step_to_memory_id[spec.step] = resp.memory.id
            step_results.append(DemoSeedStepResult(step=spec.step, title=spec.title, response=resp))

        return DemoSeedResponse(
            namespace=namespace,
            mode_label=_SHOWCASE_MODE_LABEL,
            recorded_run=False,
            steps=step_results,
        )


def reset_demo_namespace(*, store: MemoryStore, namespace: str = "demo") -> dict[str, int]:
    """Delete all data in a `demo*` namespace."""
    validate_demo_namespace(namespace)
    with _DEMO_LOCK:
        return store.reset_namespace(namespace=namespace)
