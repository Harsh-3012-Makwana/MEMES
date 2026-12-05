"""Unit tests for shared normalization, temporal parsing, intervals, and confidence."""

from __future__ import annotations

import pytest

from memorymesh.normalize import (
    build_fts_match_query,
    canonical_key,
    canonical_predicate,
    compare_timestamps,
    compute_confidence,
    context_relation,
    expand_predicate_search_tokens,
    is_valid_at,
    normalize_context_tags,
    parse_timestamp,
    tokenize_for_fts,
)


def test_canonical_key_and_fts_tokenization() -> None:
    """Entity/predicate keys and FTS5 queries stay safe on symbols and punctuation."""
    assert canonical_key("  Server A (Prod-01) ") == "server_a_prod_01"
    assert canonical_key("Python version") == "python_version"
    assert canonical_key("!!!") == "unknown"

    tokens = tokenize_for_fts('Server A migrated to Python 3.12; "OR" NOT*')
    assert tokens == ["server", "migrated", "python", "3", "12", "or", "not"]
    all_tokens = tokenize_for_fts(
        'Server A migrated to Python 3.12; "OR" NOT*', drop_stopwords=False
    )
    assert all_tokens == ["server", "a", "migrated", "to", "python", "3", "12", "or", "not"]
    fts = build_fts_match_query(tokens)
    assert fts == '"server" OR "migrated" OR "python" OR "3" OR "12" OR "or" OR "not"'
    assert build_fts_match_query([]) is None


def test_context_normalization_and_relations() -> None:
    """Context comparison separates same, disjoint, and specialized scopes."""
    assert normalize_context_tags({" Env ": " PROD ", "bad": ""}) == {"env": "prod"}
    assert context_relation({"env": "prod"}, {"env": "prod"}) == "same"
    assert context_relation({"env": "prod"}, {"env": "sandbox"}) == "disjoint"
    assert context_relation({}, {"env": "sandbox"}) == "specialized"
    assert context_relation({"env": "prod"}, {"env": "prod", "region": "eu"}) == "specialized"


def test_parse_timestamp_exact_partial_ambiguous_and_missing() -> None:
    """Exact, partial, missing, and ambiguous dates return accurate precision markers."""
    assert parse_timestamp("2026-11-15") == ("2026-11-15T00:00:00Z", "exact")
    assert parse_timestamp("2025-01") == ("2025-01-01T00:00:00Z", "approximate")
    assert parse_timestamp("Jan 2025") == ("2025-01-01T00:00:00Z", "approximate")
    assert parse_timestamp("2024") == ("2024-01-01T00:00:00Z", "approximate")
    assert parse_timestamp("November 15, 2026") == ("2026-11-15T00:00:00Z", "exact")

    assert parse_timestamp(None) == (None, "missing")
    assert parse_timestamp("recently") == (None, "missing")
    assert parse_timestamp("recently", default_ingest_iso="2026-12-01T10:00:00Z") == (
        "2026-12-01T10:00:00Z",
        "inferred_ingest",
    )


def test_half_open_validity_interval_boundaries() -> None:
    """Half-open interval [valid_from, valid_to) handles exact boundary transitions."""
    start = "2025-01-01T00:00:00Z"
    end = "2026-11-01T00:00:00Z"

    assert is_valid_at(start, end, "2024-12-31T23:59:59Z") is False
    assert is_valid_at(start, end, "2025-01-01T00:00:00Z") is True
    assert is_valid_at(start, end, "2026-06-01T00:00:00Z") is True
    assert is_valid_at(start, end, "2026-11-01T00:00:00Z") is False
    assert is_valid_at(end, None, "2026-11-01T00:00:00Z") is True
    assert is_valid_at(start, end, "invalid-date") is False


def test_compare_timestamps_and_confidence_clamping() -> None:
    """Timestamp comparison and deterministic confidence stay ordered and bounded."""
    assert compare_timestamps("2025-01-01", "2026-01-01") == -1
    assert compare_timestamps("2026-01-01", "2026-01-01T00:00:00Z") == 0
    assert compare_timestamps("2026-02-01", "2026-01-01") == 1
    assert compare_timestamps("recently", "2026-01-01") is None

    score = compute_confidence(0.9, 0.8, 0.8, corroborations=1, contradictions=0)
    assert score == pytest.approx(0.9)
    assert compute_confidence(1.0, 1.0, 1.0, corroborations=5) == 1.0
    assert compute_confidence(0.0, 0.0, 0.0, contradictions=3) == 0.0


def test_canonical_predicate_aliases_case_whitespace_and_unknowns() -> None:
    """Deliberate synonyms map cleanly to canonical keys while unknowns pass through."""
    aliases = (
        "residence",
        "lives_in",
        "home_city",
        "city",
        "based_in",
        "current_location",
        "living_in",
    )
    for alias in aliases:
        assert canonical_predicate(alias) == "location"

    assert canonical_predicate("  Residence  ") == "location"
    assert canonical_predicate("Lives-In") == "location"
    assert canonical_predicate("  CURRENT location\t") == "location"
    assert canonical_predicate("HOME CITY") == "location"

    assert canonical_predicate("python_version") == "python_version"
    assert canonical_predicate("Deployment Mode") == "deployment_mode"
    assert canonical_predicate("  database_engine ") == "database_engine"
    assert canonical_predicate("!!!") == "unknown"

    toks = tokenize_for_fts("Mira residence")
    assert expand_predicate_search_tokens(toks, "Mira residence") == [
        "mira",
        "residence",
        "location",
    ]
    phrase_toks = tokenize_for_fts("Mira lives in")
    assert expand_predicate_search_tokens(phrase_toks, "Mira lives in") == [
        "mira",
        "lives",
        "location",
    ]
    unk_toks = tokenize_for_fts("Mira python version")
    assert expand_predicate_search_tokens(unk_toks, "Mira python version") == unk_toks
