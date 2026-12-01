"""Deterministic rule-based claim extractor and conflict decider.

Serves two roles:
1. The non-LLM baseline (`rule_baseline`) evaluated on the same harness as LLMs.
2. The offline/degraded fallback (`rule_fallback`) when all LLM providers fail.
"""

from __future__ import annotations

import re

from memorymesh.normalize import (
    canonical_key,
    context_relation,
    normalize_claim_text,
    normalize_context_tags,
)
from memorymesh.schemas import (
    ConflictDecisionProposal,
    DatePrecision,
    ExtractedClaim,
    MemoryRecord,
    SourceInput,
)

_LEADING_DATE_RE = re.compile(
    r"^(?:in|on|as\s+of|since|from)\s+"
    r"(\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}Z?)?|\d{4}[-/]\d{1,2}|\d{4}|"
    r"(?:jan|january|feb|february|mar|march|apr|april|may|jun|june|jul|july|"
    r"aug|august|sep|sept|september|oct|october|nov|november|dec|december)"
    r"(?:\s+\d{1,2},?)?\s+\d{4})\s*,?\s*",
    re.IGNORECASE,
)
_AMBIGUOUS_PREFIX_RE = re.compile(
    r"^(?:recently|previously|earlier|before|at\s+some\s+point|currently)\s*,?\s*",
    re.IGNORECASE,
)
_CONTEXT_PATTERNS: list[tuple[re.Pattern[str], tuple[str, str]]] = [
    (re.compile(r"\bin\s+(?:the\s+)?(?:prod|production)\b", re.I), ("env", "prod")),
    (re.compile(r"\bin\s+(?:the\s+)?staging\b", re.I), ("env", "staging")),
    (re.compile(r"\bin\s+(?:the\s+)?sandbox\b", re.I), ("env", "sandbox")),
    (re.compile(r"\bin\s+(?:the\s+)?(?:dev|development)\b", re.I), ("env", "dev")),
    (re.compile(r"\bin\s+(?:the\s+)?test(?:ing)?\b", re.I), ("env", "test")),
    (re.compile(r"\bat\s+work\b", re.I), ("scope", "work")),
    (re.compile(r"\bat\s+home\b", re.I), ("scope", "home")),
    (re.compile(r"\bfor\s+mobile\b", re.I), ("platform", "mobile")),
    (re.compile(r"\bfor\s+web\b", re.I), ("platform", "web")),
]
_POSSESSIVE_IS_RE = re.compile(
    r"^(?P<subj>.+?)'s\s+(?P<pred>[a-zA-Z0-9 _-]+?)\s+(?:is|are|was|were)\s+(?P<obj>.+)$",
    re.I,
)
_DEPENDS_RE = re.compile(
    r"^(?P<subj>.+?)\s+(?:depends\s+on|relies\s+on|requires)\s+(?P<obj>.+)$",
    re.I,
)
_MIGRATED_RE = re.compile(
    r"^(?P<subj>.+?)\s+(?:migrated|switched|upgraded|moved|changed|updated|transitioned)"
    r"(?:\s+from\s+.+?)?\s+to\s+(?P<obj>.+)$",
    re.I,
)
_REPLACED_RE = re.compile(
    r"^(?P<subj>.+?)\s+replaced\s+.+?\s+with\s+(?P<obj>.+)$",
    re.I,
)
_ALSO_RE = re.compile(
    r"^(?:(?:correction|update|note|amendment)\s*:\s*)?"
    r"(?P<subj>.+?)\s+(?:also\s+(?:uses|runs|has|supports|includes|requires)|"
    r"(?:uses|runs)\s+.+?\s+with|with\s+added)\s+(?P<obj>.+)$",
    re.I,
)
_USES_RUNS_RE = re.compile(
    r"^(?P<subj>.+?)\s+(?P<verb>uses|used|runs|ran|has|had|supports|is|was|lives\s+in|relocated\s+to)\s+(?P<obj>.+)$",
    re.I,
)
_RETIREMENT_RE = re.compile(
    r"\b(?:no\s+longer|deprecated|decommissioned|stopped\s+using|retired)\b",
    re.I,
)
_REFINEMENT_CUE_RE = re.compile(
    r"\b(?:also|additionally|including|along\s+with|with\s+port|with\s+flag|"
    r"correction:|amendment:|note:|clarification:)\b",
    re.I,
)
_SUPERSESSION_CUE_RE = re.compile(
    r"\b(?:migrated|switched|upgraded|moved|replaced|changed\s+to|updated\s+to|"
    r"now\s+uses|now\s+runs|relocated\s+to|no\s+longer)\b",
    re.I,
)


def _infer_predicate(verb_or_hint: str, object_value: str) -> str:
    combined = f"{verb_or_hint} {object_value}".lower()
    if "python" in combined:
        return "python_version"
    if "node" in combined:
        return "node_version"
    if "postgres" in combined or "sqlite" in combined or "mysql" in combined:
        return "database_engine"
    if "port" in combined:
        return "port"
    if "timeout" in combined:
        return "timeout"
    if "lives in" in combined or "relocated to" in combined or "region" in combined:
        return "location"
    return canonical_key(verb_or_hint)


def _strip_context_phrases(text: str) -> tuple[str, dict[str, str]]:
    extracted: dict[str, str] = {}
    cleaned = text
    for pattern, (key, value) in _CONTEXT_PATTERNS:
        if pattern.search(cleaned):
            extracted[key] = value
            cleaned = pattern.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.;")
    return cleaned, extracted


class RuleExtractor:
    """Deterministic pattern-based claim extractor."""

    engine_name: str = "rule_baseline"
    provider_name: str = "none"
    model_version: str = "rule-v1"
    prompt_version: str = "none"

    def extract(
        self,
        text: str,
        *,
        explicit_valid_from: str | None = None,
        explicit_context: dict[str, str] | None = None,
    ) -> ExtractedClaim:
        """Extract a structured claim deterministically from raw text."""
        working = text.strip().rstrip(".!")
        valid_from_text = explicit_valid_from
        date_precision: DatePrecision = "exact" if explicit_valid_from else "missing"

        if not explicit_valid_from:
            if date_match := _LEADING_DATE_RE.match(working):
                valid_from_text = date_match.group(1).strip()
                date_precision = "approximate" if len(valid_from_text) <= 8 else "exact"
                working = working[date_match.end() :].strip()
            elif amb_match := _AMBIGUOUS_PREFIX_RE.match(working):
                marker = amb_match.group(0).strip().rstrip(",").lower()
                valid_from_text = marker
                date_precision = "missing"
                working = working[amb_match.end() :].strip()

        working_no_ctx, inline_ctx = _strip_context_phrases(working)
        merged_ctx = normalize_context_tags({**inline_ctx, **(explicit_context or {})})

        is_retirement = bool(_RETIREMENT_RE.search(working_no_ctx))
        depends_on: list[str] = []
        subject = working_no_ctx
        predicate = "statement"
        object_value = working_no_ctx

        if m := _POSSESSIVE_IS_RE.match(working_no_ctx):
            subject = m.group("subj").strip()
            predicate = _infer_predicate(m.group("pred"), m.group("obj"))
            object_value = m.group("obj").strip()
        elif m := _DEPENDS_RE.match(working_no_ctx):
            subject = m.group("subj").strip()
            predicate = "depends_on"
            object_value = m.group("obj").strip()
            # Heuristic: capture first two words as candidate target subject hint
            dep_words = object_value.split()
            if dep_words:
                depends_on.append(" ".join(dep_words[:2]))
        elif (
            (m := _MIGRATED_RE.match(working_no_ctx))
            or (m := _REPLACED_RE.match(working_no_ctx))
            or (m := _ALSO_RE.match(working_no_ctx))
        ):
            subject = m.group("subj").strip()
            object_value = m.group("obj").strip()
            predicate = _infer_predicate("uses", object_value)
        elif m := _USES_RUNS_RE.match(working_no_ctx):
            subject = m.group("subj").strip()
            verb = m.group("verb").strip()
            object_value = m.group("obj").strip()
            predicate = _infer_predicate(verb, object_value)

        return ExtractedClaim(
            subject=subject[:200] or "unknown",
            predicate=predicate[:120] or "statement",
            object_value=object_value[:500] or working[:500],
            normalized_claim=normalize_claim_text(text),
            context_tags=merged_ctx,
            valid_from_text=valid_from_text,
            valid_to_text=None,
            date_precision=date_precision,
            depends_on_subjects=depends_on,
            extraction_confidence=0.75,
            is_negation_or_retirement=is_retirement,
        )


class RuleDecider:
    """Deterministic rule-based conflict decider (`rule_baseline` / `rule_fallback`)."""

    def __init__(self, *, engine_name: str = "rule_baseline") -> None:
        self.engine_name = engine_name
        self.provider_name = "none"
        self.model_version = "rule-v1"
        self.prompt_version = "none"

    def decide(
        self,
        *,
        raw_text: str,
        claim: ExtractedClaim,
        source: SourceInput,
        candidates: list[MemoryRecord],
    ) -> ConflictDecisionProposal:
        """Propose REPLACE, MODIFY, COEXIST, or REJECT deterministically."""
        del source  # Trust floor is enforced deterministically in policy.py
        if not candidates:
            return ConflictDecisionProposal(
                decision="COEXIST",
                target_memory_ids=[],
                relation_type=None,
                reason="No related candidate memories found; storing as net-new fact.",
                confidence=0.85,
                is_novel=True,
                proposed_valid_from=claim.valid_from_text,
            )

        subj_key = canonical_key(claim.subject)
        pred_key = canonical_key(claim.predicate)
        obj_norm = normalize_claim_text(claim.object_value)

        active_candidates = [c for c in candidates if c.status == "active"]
        pool = active_candidates or candidates

        # 1. Exact duplicate check against active candidates
        for cand in active_candidates:
            ctx_rel = context_relation(cand.context_tags, claim.context_tags)
            same_claim = cand.normalized_claim == claim.normalized_claim
            same_triple = (
                cand.subject_key == subj_key
                and cand.predicate_key == pred_key
                and normalize_claim_text(cand.object_value) == obj_norm
                and ctx_rel == "same"
            )
            if same_claim or same_triple:
                return ConflictDecisionProposal(
                    decision="REJECT",
                    target_memory_ids=[cand.id],
                    relation_type="SUPPORTS",
                    reason="Redundant duplicate of an already active memory.",
                    confidence=0.95,
                    is_novel=False,
                    proposed_valid_from=claim.valid_from_text,
                )

        # 2. Match candidates on same subject (or subject+predicate)
        same_subject = [c for c in pool if c.subject_key == subj_key]
        if same_subject:
            # Dependency linkage
            if pred_key == "depends_on":
                return ConflictDecisionProposal(
                    decision="COEXIST",
                    target_memory_ids=[same_subject[0].id],
                    relation_type="DEPENDS_ON",
                    reason="Statement expresses a dependency relationship on an existing memory.",
                    confidence=0.82,
                    is_novel=False,
                    proposed_valid_from=claim.valid_from_text,
                    dependency_targets=[same_subject[0].id],
                )

            # Check same predicate matches first
            same_pred = [c for c in same_subject if c.predicate_key == pred_key]
            target_pool = same_pred or same_subject

            # Check refinement / MODIFY cues
            if _REFINEMENT_CUE_RE.search(raw_text):
                same_ctx_targets = [
                    c
                    for c in target_pool
                    if context_relation(c.context_tags, claim.context_tags) != "disjoint"
                ]
                if same_ctx_targets:
                    return ConflictDecisionProposal(
                        decision="MODIFY",
                        target_memory_ids=[same_ctx_targets[0].id],
                        relation_type="MODIFIES",
                        reason="Incoming statement refines or adds details to an existing memory.",
                        confidence=0.80,
                        is_novel=False,
                        proposed_valid_from=claim.valid_from_text,
                    )

            # Check context separation -> COEXIST
            for cand in target_pool:
                ctx_rel = context_relation(cand.context_tags, claim.context_tags)
                if ctx_rel == "disjoint" or ctx_rel == "specialized":
                    return ConflictDecisionProposal(
                        decision="COEXIST",
                        target_memory_ids=[cand.id],
                        relation_type="COEXISTS_WITH",
                        reason="Claims apply to distinct or specialized contexts.",
                        confidence=0.88,
                        is_novel=False,
                        proposed_valid_from=claim.valid_from_text,
                    )

            # Same subject + same predicate + same context -> REPLACE
            if same_pred:
                target = same_pred[0]
                cue = (
                    "explicit update cue" if _SUPERSESSION_CUE_RE.search(raw_text) else "new value"
                )
                return ConflictDecisionProposal(
                    decision="REPLACE",
                    target_memory_ids=[target.id],
                    relation_type="SUPERSEDES",
                    reason=f"Supersedes prior {pred_key} value on same subject/context ({cue}).",
                    confidence=0.85,
                    is_novel=False,
                    proposed_valid_from=claim.valid_from_text,
                )

        # 3. Dependency hint referencing candidate subject
        if claim.depends_on_subjects:
            dep_keys = {canonical_key(s) for s in claim.depends_on_subjects}
            for cand in pool:
                if cand.subject_key in dep_keys or any(
                    k in cand.normalized_claim for k in dep_keys if k != "unknown"
                ):
                    return ConflictDecisionProposal(
                        decision="COEXIST",
                        target_memory_ids=[cand.id],
                        relation_type="DEPENDS_ON",
                        reason="New memory depends on an existing candidate memory.",
                        confidence=0.80,
                        is_novel=False,
                        proposed_valid_from=claim.valid_from_text,
                        dependency_targets=[cand.id],
                    )

        # 4. Related candidates exist, but different attribute -> COEXIST (not novel)
        return ConflictDecisionProposal(
            decision="COEXIST",
            target_memory_ids=[pool[0].id],
            relation_type="COEXISTS_WITH",
            reason="Related subject/tokens exist, but claims describe compatible attributes.",
            confidence=0.80,
            is_novel=False,
            proposed_valid_from=claim.valid_from_text,
        )
