"""Regression test: predicate alias drift must link out-of-order historical backfills."""

from __future__ import annotations

import json
import re
from pathlib import Path

from memorymesh.config import ProviderConfig, Settings
from memorymesh.db.store import MemoryStore
from memorymesh.engine.pipeline import MemoryPipeline
from memorymesh.engine.retrieval import MemoryRetriever
from memorymesh.llm.base import AdapterResult
from memorymesh.llm.gateway import LLMGateway
from memorymesh.schemas import QueryRequest, SourceInput


class _MiraAliasDriftAdapter:
    """Fake LLM adapter simulating predicate drift ('location' vs 'residence')."""

    @staticmethod
    def _extract_untrusted_claim(user_msg: str) -> str:
        match = re.search(
            r"<untrusted_claim>\s*(.*?)\s*</untrusted_claim>",
            user_msg,
            re.DOTALL,
        )
        return match.group(1) if match else user_msg

    @staticmethod
    def _extract_candidates(user_msg: str) -> list[dict[str, object]]:
        match = re.search(
            r"<stored_memory_data>\s*(.*?)\s*</stored_memory_data>",
            user_msg,
            re.DOTALL,
        )
        if not match:
            return []
        block = match.group(1).strip()
        if not block or block == "(none)":
            return []
        return [json.loads(line) for line in block.splitlines() if line.strip()]

    def complete(
        self,
        *,
        provider: ProviderConfig,
        api_key: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        timeout_seconds: float,
    ) -> AdapterResult:
        del provider, api_key, temperature, max_tokens, timeout_seconds
        sys_msg = messages[0]["content"]
        user_msg = messages[1]["content"]
        claim_text = self._extract_untrusted_claim(user_msg)

        if "ExtractedClaim" in sys_msg:
            if "Pune" in claim_text:
                payload = {
                    "subject": "Mira",
                    "predicate": "location",
                    "object_value": "Pune",
                    "normalized_claim": "mira lives in pune",
                    "context_tags": {"place": "home"},
                    "valid_from_text": "2024-06-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": [],
                    "extraction_confidence": 0.96,
                    "is_negation_or_retirement": False,
                }
            elif "Nagpur" in claim_text:
                payload = {
                    "subject": "Mira",
                    "predicate": "location",
                    "object_value": "Nagpur",
                    "normalized_claim": "mira moved to nagpur in august 2026",
                    "context_tags": {"place": "home"},
                    "valid_from_text": "2026-08-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": [],
                    "extraction_confidence": 0.96,
                    "is_negation_or_retirement": False,
                }
            elif "Surat" in claim_text:
                payload = {
                    "subject": "Mira",
                    "predicate": "residence",
                    "object_value": "Surat",
                    "normalized_claim": "in 2023, mira lived in surat",
                    "context_tags": {"place": "home"},
                    "valid_from_text": "2023-01-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": [],
                    "extraction_confidence": 0.95,
                    "is_negation_or_retirement": False,
                }
            elif "Indore" in claim_text:
                payload = {
                    "subject": "Mira",
                    "predicate": "based_in",
                    "object_value": "Indore",
                    "normalized_claim": "mira works based in indore",
                    "context_tags": {"place": "work"},
                    "valid_from_text": "2025-03-01",
                    "valid_to_text": None,
                    "date_precision": "exact",
                    "depends_on_subjects": [],
                    "extraction_confidence": 0.95,
                    "is_negation_or_retirement": False,
                }
            else:
                raise AssertionError(f"Unexpected claim in extract prompt: {claim_text}")
            return AdapterResult(
                raw_text=json.dumps(payload),
                token_usage={"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
                latency_ms=5,
            )

        candidates = self._extract_candidates(user_msg)
        if "Nagpur" in claim_text:
            pune_id = next(str(c["id"]) for c in candidates if str(c.get("object")) == "Pune")
            decision = {
                "decision": "REPLACE",
                "target_memory_ids": [pune_id],
                "relation_type": "SUPERSEDES",
                "reason": "Relocation to Nagpur in August 2026 supersedes Pune.",
                "confidence": 0.95,
                "is_novel": False,
                "proposed_valid_from": "2026-08-01",
                "dependency_targets": [],
            }
        elif "Surat" in claim_text:
            # Simulate LLM missing the predicate-synonym link and proposing COEXIST directly
            decision = {
                "decision": "COEXIST",
                "target_memory_ids": [],
                "relation_type": None,
                "reason": "Residence predicate treated independently by LLM.",
                "confidence": 0.88,
                "is_novel": False,
                "proposed_valid_from": "2023-01-01",
                "dependency_targets": [],
            }
        elif "Indore" in claim_text:
            pune_id = next(str(c["id"]) for c in candidates if str(c.get("object")) == "Pune")
            decision = {
                "decision": "REPLACE",
                "target_memory_ids": [pune_id],
                "relation_type": "SUPERSEDES",
                "reason": "Work office location proposed against Pune.",
                "confidence": 0.92,
                "is_novel": False,
                "proposed_valid_from": "2025-03-01",
                "dependency_targets": [],
            }
        else:
            decision = {
                "decision": "COEXIST",
                "target_memory_ids": [],
                "relation_type": None,
                "reason": "Novel location fact.",
                "confidence": 0.92,
                "is_novel": True,
                "proposed_valid_from": "2024-06-01",
                "dependency_targets": [],
            }
        return AdapterResult(
            raw_text=json.dumps(decision),
            token_usage={"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            latency_ms=5,
        )


def _make_gateway(tmp_path: Path) -> tuple[Settings, LLMGateway]:
    settings = Settings(
        _env_file=None,
        MEMORYMESH_DB_PATH=str(tmp_path / "backfill.db"),
        MEMORYMESH_RUNS_DIR=str(tmp_path / "runs"),
        GROQ_API_KEY="gsk_fake_key",
        GROQ_MODEL="groq-fake-demo",
        GROQ_ENABLED=True,
        GROQ_PRIORITY=1,
        GEMINI_API_KEY=None,
        CEREBRAS_API_KEY=None,
        NVIDIA_API_KEY=None,
        OPENROUTER_API_KEY=None,
        MISTRAL_API_KEY=None,
        GITHUB_TOKEN=None,
    )
    adapter = _MiraAliasDriftAdapter()
    gw = LLMGateway(
        settings=settings,
        gemini_adapter=adapter,  # type: ignore[arg-type]
        openai_adapter=adapter,  # type: ignore[arg-type]
        runs_dir=tmp_path / "runs",
    )
    return settings, gw


def test_out_of_order_backfill_links_residence_alias_to_location_lineage(tmp_path: Path) -> None:
    """Older 'residence' claim must close at earliest later 'location' lineage valid_from."""
    settings, gateway = _make_gateway(tmp_path)
    src = SourceInput(name="user_input", source_type="user_direct", trust_score=0.85)

    with MemoryStore(tmp_path / "backfill.db") as store:
        pipeline = MemoryPipeline(store, settings=settings, gateway=gateway)
        retriever = MemoryRetriever(store)

        r_pune = pipeline.ingest_text(
            "Mira lives in Pune.",
            namespace="mira_ns",
            source=src,
            valid_from="2024-06-01",
            context_tags={"place": "home"},
            ingested_at="2024-06-01T10:00:00Z",
        )
        assert r_pune.memory is not None
        assert r_pune.memory.status == "active"

        r_nagpur = pipeline.ingest_text(
            "Mira moved to Nagpur in August 2026.",
            namespace="mira_ns",
            source=src,
            valid_from="2026-08-01",
            context_tags={"place": "home"},
            ingested_at="2026-08-01T10:00:00Z",
        )
        assert r_nagpur.decision_event.decision_engine == "llm"
        assert r_nagpur.decision_event.decision == "REPLACE"
        assert r_nagpur.memory is not None
        assert r_nagpur.memory.status == "active"

        r_surat = pipeline.ingest_text(
            "In 2023, Mira lived in Surat.",
            namespace="mira_ns",
            source=src,
            valid_from="2023-01-01",
            context_tags={"place": "home"},
            ingested_at="2026-09-01T10:00:00Z",
        )
        assert r_surat.decision_event.decision_engine in ("llm", "policy_guard")
        assert r_surat.memory is not None
        assert r_surat.memory.status == "superseded"
        assert r_surat.memory.status != "active"
        assert r_surat.memory.valid_to == "2024-06-01T00:00:00Z"

        as_of_2025 = retriever.query(
            QueryRequest(
                query="Mira location",
                namespace="mira_ns",
                mode="as_of",
                as_of="2025-01-01",
                context_tags={"place": "home"},
            )
        )
        assert [item.memory.object_value for item in as_of_2025.results] == ["Pune"]

        as_of_2025_alias = retriever.query(
            QueryRequest(
                query="Mira residence",
                namespace="mira_ns",
                mode="as_of",
                as_of="2025-01-01",
                context_tags={"place": "home"},
            )
        )
        assert [item.memory.object_value for item in as_of_2025_alias.results] == ["Pune"]


def test_disjoint_context_aliased_predicates_still_coexist(tmp_path: Path) -> None:
    """Two facts with aliased predicates in disjoint contexts (home vs work) must COEXIST."""
    settings, gateway = _make_gateway(tmp_path)
    src = SourceInput(name="user_input", source_type="user_direct", trust_score=0.85)

    with MemoryStore(tmp_path / "coexist.db") as store:
        pipeline = MemoryPipeline(store, settings=settings, gateway=gateway)

        r_home = pipeline.ingest_text(
            "Mira lives in Pune.",
            namespace="mira_ctx",
            source=src,
            valid_from="2024-06-01",
            context_tags={"place": "home"},
            ingested_at="2024-06-01T10:00:00Z",
        )
        assert r_home.memory is not None
        assert r_home.memory.predicate_key == "location"
        assert r_home.memory.status == "active"

        r_work = pipeline.ingest_text(
            "Mira is based in Indore for work.",
            namespace="mira_ctx",
            source=src,
            valid_from="2025-03-01",
            context_tags={"place": "work"},
            ingested_at="2025-03-01T10:00:00Z",
        )
        assert r_work.decision_event.decision == "COEXIST"
        assert r_work.memory is not None
        assert r_work.memory.predicate_key == "location"
        assert r_work.memory.status == "active"

        pune_now = store.get_memory(r_home.memory.id, namespace="mira_ctx")
        assert pune_now is not None
        assert pune_now.status == "active"
