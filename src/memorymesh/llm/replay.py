"""Deterministic hash-keyed LLM record/replay fixture store (post-freeze)."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from memorymesh.llm.base import redact_secret
from memorymesh.llm.prompts import escape_xml_delimiters
from memorymesh.normalize import utc_now_iso
from memorymesh.schemas import ExtractedClaim, MemoryRecord, SourceInput

DEFAULT_REPLAY_FIXTURES_PATH = Path("fixtures/llm_replay/demo_fixtures.json")
ReplayStage = Literal["extract", "decide"]


class ReplayCacheMissError(RuntimeError):
    """Raised in MEMORYMESH_REPLAY=true mode when no fixture matches the input hash."""

    def __init__(
        self,
        *,
        stage: str,
        prompt_version: str,
        cache_key: str,
        input_summary: str,
        fixtures_path: Path | None = None,
    ) -> None:
        self.stage = stage
        self.prompt_version = prompt_version
        self.cache_key = cache_key
        self.input_summary = input_summary
        self.fixtures_path = fixtures_path
        path_note = f" in {fixtures_path}" if fixtures_path is not None else ""
        super().__init__(
            f"LLM replay cache miss{path_note} for stage={stage!r}, "
            f"prompt_version={prompt_version!r}, key={cache_key[:16]}... "
            f"({input_summary}). Disable MEMORYMESH_REPLAY or run "
            "'python -m memorymesh.llm.replay record' with live keys to record fixtures."
        )


class ReplayFixtureEntry(BaseModel):
    """Single validated raw LLM response cached under its input hash."""

    cache_key: str
    stage: ReplayStage
    prompt_version: str
    provider: str
    model: str
    raw_output: str
    token_usage: dict[str, int] = Field(default_factory=dict)
    validation_status: str = "valid"
    recorded_at: str
    input_preview: str = ""


class ReplayFixtureFile(BaseModel):
    """On-disk container for recorded LLM replay fixtures."""

    schema_version: int = 1
    entries: dict[str, ReplayFixtureEntry] = Field(default_factory=dict)


def _candidate_sort_key(mem: MemoryRecord) -> tuple[str, str, str, str, str, str, str, str]:
    """Stable sort key excluding volatile DB IDs and ingestion timestamps."""
    return (
        mem.subject_key,
        mem.predicate_key,
        mem.valid_from or "",
        mem.valid_to or "",
        mem.object_value,
        json.dumps(mem.context_tags, sort_keys=True, ensure_ascii=False),
        mem.status,
        mem.normalized_claim,
    )


def canonicalize_extract_input(
    *,
    text: str,
    explicit_valid_from: str | None,
    explicit_context: dict[str, str] | None,
) -> dict[str, Any]:
    """Build deterministic canonical input payload for the extract stage."""
    return {
        "explicit_context": dict(sorted((explicit_context or {}).items())),
        "explicit_valid_from": explicit_valid_from or "none",
        "untrusted_input": escape_xml_delimiters(text),
    }


def canonicalize_decide_input(
    *,
    raw_text: str,
    claim: ExtractedClaim,
    source: SourceInput,
    candidates: list[MemoryRecord],
) -> tuple[dict[str, Any], list[MemoryRecord]]:
    """Build deterministic canonical input payload for decide and positional candidate list.

    Candidate database IDs (`mem_*`) change across fresh SQLite runs, so we replace
    each ID with a deterministic positional token (`__CAND_{idx}__`) sorted by
    semantic content, valid intervals, and context rather than volatile IDs.
    """
    ordered_candidates = sorted(candidates, key=_candidate_sort_key)
    cand_items: list[dict[str, Any]] = []
    for idx, mem in enumerate(ordered_candidates):
        cand_items.append(
            {
                "candidate_ref": f"__CAND_{idx}__",
                "subject": mem.subject_key,
                "predicate": mem.predicate_key,
                "object": escape_xml_delimiters(mem.object_value),
                "context": dict(sorted(mem.context_tags.items())),
                "valid_from": mem.valid_from,
                "valid_to": mem.valid_to,
                "status": mem.status,
                "text": escape_xml_delimiters(mem.normalized_claim),
            }
        )

    claim_payload: dict[str, Any] = {
        "raw_text": escape_xml_delimiters(raw_text),
        "subject": escape_xml_delimiters(claim.subject),
        "predicate": escape_xml_delimiters(claim.predicate),
        "object_value": escape_xml_delimiters(claim.object_value),
        "normalized_claim": escape_xml_delimiters(claim.normalized_claim),
        "context_tags": dict(sorted(claim.context_tags.items())),
        "valid_from_text": claim.valid_from_text,
        "date_precision": claim.date_precision,
        "depends_on_subjects": list(claim.depends_on_subjects),
    }
    source_payload: dict[str, Any] = {
        "name": escape_xml_delimiters(source.name),
        "source_type": source.source_type,
        "trust_score": f"{source.trust_score:.2f}",
    }
    canonical = {
        "source": source_payload,
        "claim": claim_payload,
        "candidates": cand_items,
    }
    return canonical, ordered_candidates


def compute_replay_key(
    *,
    stage: ReplayStage,
    prompt_version: str,
    canonical_input: dict[str, Any],
) -> str:
    """Compute SHA-256 fixture key from `(stage, prompt_version, canonical_input)`."""
    envelope = {
        "stage": stage,
        "prompt_version": prompt_version,
        "input": canonical_input,
    }
    serialized = json.dumps(
        envelope,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def template_candidate_ids(raw_text: str, ordered_candidates: list[MemoryRecord]) -> str:
    """Replace volatile candidate IDs in recorded raw output with `__CAND_{idx}__`."""
    templated = raw_text
    indexed = sorted(
        enumerate(ordered_candidates),
        key=lambda item: (-len(item[1].id), item[0]),
    )
    for idx, cand in indexed:
        if cand.id:
            templated = templated.replace(cand.id, f"__CAND_{idx}__")
    return templated


def hydrate_candidate_ids(raw_text: str, ordered_candidates: list[MemoryRecord]) -> str:
    """Restore current run candidate IDs from `__CAND_{idx}__` placeholders."""
    hydrated = raw_text
    for idx in range(len(ordered_candidates) - 1, -1, -1):
        hydrated = hydrated.replace(f"__CAND_{idx}__", ordered_candidates[idx].id)
    return hydrated


class LLMReplayStore:
    """Thread-safe JSON fixture store for LLM record and replay."""

    def __init__(self, path: Path | str = DEFAULT_REPLAY_FIXTURES_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: ReplayFixtureFile | None = None

    def _ensure_loaded(self) -> ReplayFixtureFile:
        if self._data is not None:
            return self._data
        if self.path.exists():
            raw = self.path.read_text(encoding="utf-8")
            self._data = ReplayFixtureFile.model_validate_json(raw)
        else:
            self._data = ReplayFixtureFile()
        return self._data

    def reload(self) -> ReplayFixtureFile:
        """Force reload fixture data from disk."""
        with self._lock:
            self._data = None
            return self._ensure_loaded()

    def clear(self, *, write_empty: bool = False) -> None:
        """Clear in-memory fixtures and optionally overwrite disk file empty."""
        with self._lock:
            self._data = ReplayFixtureFile()
            if write_empty:
                self._write_locked(self._data)

    def _write_locked(self, data: ReplayFixtureFile) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        sorted_entries = dict(sorted(data.entries.items()))
        payload = ReplayFixtureFile(schema_version=data.schema_version, entries=sorted_entries)
        self.path.write_text(payload.model_dump_json(indent=2) + "\n", encoding="utf-8")

    def lookup(
        self,
        cache_key: str,
        *,
        stage: ReplayStage,
        prompt_version: str,
        input_summary: str,
    ) -> ReplayFixtureEntry:
        """Return cached fixture entry or raise `ReplayCacheMissError`."""
        with self._lock:
            data = self._ensure_loaded()
            entry = data.entries.get(cache_key)
            if entry is None:
                raise ReplayCacheMissError(
                    stage=stage,
                    prompt_version=prompt_version,
                    cache_key=cache_key,
                    input_summary=input_summary,
                    fixtures_path=self.path,
                )
            return entry

    def save_entry(
        self,
        *,
        cache_key: str,
        stage: ReplayStage,
        prompt_version: str,
        provider: str,
        model: str,
        raw_output: str,
        token_usage: dict[str, int] | None = None,
        validation_status: str = "valid",
        input_preview: str = "",
        secrets: list[str] | None = None,
    ) -> ReplayFixtureEntry:
        """Persist a single validated LLM response under `cache_key`."""
        sanitized_raw = raw_output
        for secret in secrets or []:
            sanitized_raw = redact_secret(sanitized_raw, secret)

        entry = ReplayFixtureEntry(
            cache_key=cache_key,
            stage=stage,
            prompt_version=prompt_version,
            provider=provider,
            model=model,
            raw_output=sanitized_raw,
            token_usage=dict(token_usage or {}),
            validation_status=validation_status,
            recorded_at=utc_now_iso(),
            input_preview=input_preview[:160],
        )
        with self._lock:
            data = self._ensure_loaded()
            data.entries[cache_key] = entry
            self._write_locked(data)
        return entry


def record_demo_fixtures(
    *,
    output_path: Path | str = DEFAULT_REPLAY_FIXTURES_PATH,
    namespace: str = "demo",
) -> ReplayFixtureFile:
    """Regenerate replay fixtures for the 7-step demo from real live LLM calls."""
    from memorymesh.config import get_settings
    from memorymesh.db.store import MemoryStore
    from memorymesh.demo import seed_demo_scenario
    from memorymesh.llm.gateway import LLMGateway

    target = Path(output_path)
    base_settings = get_settings()
    rec_settings = base_settings.model_copy(
        update={
            "MEMORYMESH_REPLAY": False,
            "MEMORYMESH_RECORD": True,
            "MEMORYMESH_REPLAY_FIXTURES_PATH": str(target),
        }
    )

    store_fixture = LLMReplayStore(target)
    store_fixture.clear(write_empty=True)

    with tempfile.TemporaryDirectory(prefix="mm_record_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        live_db = tmp_path / "record.db"
        live_runs = tmp_path / "runs"
        store = MemoryStore(live_db)
        gateway = LLMGateway(settings=rec_settings, runs_dir=live_runs)
        if not gateway._get_candidate_providers():
            raise RuntimeError(
                "No enabled LLM provider API keys found in environment/.env; "
                "cannot record live demo fixtures."
            )

        seed_resp = seed_demo_scenario(
            store=store,
            settings=rec_settings,
            gateway=gateway,
            namespace=namespace,
            use_recorded=False,
            reset=True,
            recorded_path=tmp_path / "unused_demo_recorded.json",
        )
        store.close()

        for step_res in seed_resp.steps:
            resp = step_res.response
            if resp.memory is not None and resp.memory.extraction_engine == "rule_fallback":
                raise RuntimeError(
                    f"Demo step {step_res.step} extraction fell back to rule_fallback; "
                    "aborting fixture recording."
                )
            if resp.decision_event.decision_engine == "rule_fallback":
                raise RuntimeError(
                    f"Demo step {step_res.step} decision fell back to rule_fallback; "
                    "aborting fixture recording."
                )

        # Self-verify zero-key deterministic replay in an isolated DB without API keys.
        keyless_env_overrides = {
            k: None
            for k in (
                "GEMINI_API_KEY",
                "GROQ_API_KEY",
                "CEREBRAS_API_KEY",
                "NVIDIA_API_KEY",
                "OPENROUTER_API_KEY",
                "MISTRAL_API_KEY",
            )
        }
        replay_settings = rec_settings.model_copy(
            update={
                "MEMORYMESH_REPLAY": True,
                "MEMORYMESH_RECORD": False,
                "MEMORYMESH_REPLAY_FIXTURES_PATH": str(target),
                **keyless_env_overrides,
            }
        )
        replay_store = MemoryStore(tmp_path / "verify_replay.db")
        replay_gw = LLMGateway(settings=replay_settings, runs_dir=tmp_path / "runs_verify")
        replay_resp = seed_demo_scenario(
            store=replay_store,
            settings=replay_settings,
            gateway=replay_gw,
            namespace=namespace,
            use_recorded=False,
            reset=True,
            recorded_path=tmp_path / "unused_demo_recorded.json",
        )
        replay_store.close()

        for live_step, rep_step in zip(seed_resp.steps, replay_resp.steps, strict=True):
            if (
                live_step.response.decision_event.decision
                != rep_step.response.decision_event.decision
            ):
                raise RuntimeError(
                    f"Replay verification mismatch on step {live_step.step}: "
                    f"live={live_step.response.decision_event.decision}, "
                    f"replay={rep_step.response.decision_event.decision}"
                )

    return LLMReplayStore(target).reload()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for recording/inspecting LLM replay fixtures."""
    parser = argparse.ArgumentParser(description="MemoryMesh LLM replay fixture tool")
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser(
        "record",
        help="Run the 7-step demo against live LLM keys and write replay fixtures.",
    )
    rec.add_argument(
        "--output",
        default=str(DEFAULT_REPLAY_FIXTURES_PATH),
        help="Fixture JSON output path (default: fixtures/llm_replay/demo_fixtures.json).",
    )
    rec.add_argument(
        "--namespace",
        default="demo",
        help="Demo namespace passed during fixture recording (must start with 'demo').",
    )

    args = parser.parse_args(argv)
    if args.command == "record":
        fixture_file = record_demo_fixtures(output_path=args.output, namespace=args.namespace)
        print(
            f"Recorded {len(fixture_file.entries)} fixture entries to {args.output} "
            "and verified zero-key replay."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
