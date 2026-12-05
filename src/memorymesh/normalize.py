"""Single shared module for normalization, temporal parsing, intervals, and confidence.

Hard Rule #10: Ingestion, retrieval, policy resolution, and evaluation MUST share this
exact module to eliminate feature/normalization skew.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from memorymesh.schemas import DatePrecision

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_FTS_TOKEN_RE = re.compile(r"[a-z0-9]+")
_YEAR_ONLY_RE = re.compile(r"^\d{4}$")
_YEAR_MONTH_RE = re.compile(r"^(\d{4})[-/](\d{1,2})$")
_YMD_SLASH_RE = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$")
_MONTH_YEAR_TEXT_RE = re.compile(r"^([a-zA-Z]{3,9})\s+(\d{4})$")
_DAY_MONTH_YEAR_TEXT_RE = re.compile(r"^(\d{1,2})\s+([a-zA-Z]{3,9}),?\s+(\d{4})$")
_MONTH_DAY_YEAR_TEXT_RE = re.compile(r"^([a-zA-Z]{3,9})\s+(\d{1,2}),?\s+(\d{4})$")

_AMBIGUOUS_DATE_MARKERS = {
    "",
    "unknown",
    "missing",
    "recently",
    "previously",
    "before",
    "earlier",
    "now",
    "today",
    "currently",
    "soon",
    "tbd",
    "n/a",
    "none",
}

_MONTH_NAMES = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_STOPWORDS = {
    "a",
    "an",
    "the",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "to",
    "of",
    "in",
    "on",
    "at",
    "for",
    "with",
    "by",
    "from",
    "that",
    "this",
    "it",
    "as",
}


# Deliberate, limited synonym list for common predicate-name drift across extractors
# (e.g., residence / lives_in -> location). Unknown predicates stay unchanged.
_PREDICATE_ALIASES: dict[str, str] = {
    "residence": "location",
    "lives_in": "location",
    "home_city": "location",
    "city": "location",
    "based_in": "location",
    "current_location": "location",
    "living_in": "location",
}


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted consistently as ISO-8601 Z."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_key(text: str) -> str:
    """Normalize an entity or predicate string into a stable snake_case key."""
    cleaned = _NON_ALNUM_RE.sub("_", text.strip().lower()).strip("_")
    return cleaned or "unknown"


def canonical_predicate(text: str) -> str:
    """Normalize a predicate string and map known synonyms to canonical keys."""
    key = canonical_key(text)
    return _PREDICATE_ALIASES.get(key, key)


def normalize_claim_text(text: str) -> str:
    """Normalize claim prose for deterministic comparison and duplicate checks."""
    return " ".join(text.strip().lower().split())


def tokenize_for_fts(text: str, *, drop_stopwords: bool = True) -> list[str]:
    """Extract safe alphanumeric search tokens for SQLite FTS5 matching."""
    tokens = _FTS_TOKEN_RE.findall(text.lower())
    seen: set[str] = set()
    result: list[str] = []
    for tok in tokens:
        if drop_stopwords and tok in _STOPWORDS:
            continue
        if tok not in seen:
            seen.add(tok)
            result.append(tok)
    return result


def build_fts_match_query(tokens: list[str]) -> str | None:
    """Build a safe SQLite FTS5 OR query where each token is double-quoted."""
    safe_terms = [f'"{tok}"' for tok in tokens if tok.isalnum()]
    if not safe_terms:
        return None
    return " OR ".join(safe_terms)


def expand_predicate_search_tokens(tokens: list[str], raw_text: str = "") -> list[str]:
    """Append canonical predicate targets when query tokens/phrases match an alias."""
    expanded = list(tokens)
    seen = set(tokens)
    for tok in tokens:
        mapped = _PREDICATE_ALIASES.get(tok)
        if mapped and mapped not in seen:
            seen.add(mapped)
            expanded.append(mapped)

    if raw_text:
        all_tokens = tokenize_for_fts(raw_text, drop_stopwords=False)
        for idx in range(len(all_tokens) - 1):
            bigram = f"{all_tokens[idx]}_{all_tokens[idx + 1]}"
            mapped = _PREDICATE_ALIASES.get(bigram)
            if mapped and mapped not in seen:
                seen.add(mapped)
                expanded.append(mapped)
    return expanded


def normalize_context_tags(tags: dict[str, str] | None) -> dict[str, str]:
    """Normalize context key/value pairs deterministically."""
    if not tags:
        return {}
    normalized: dict[str, str] = {}
    for raw_k, raw_v in tags.items():
        k = canonical_key(raw_k)
        v = raw_v.strip().lower()
        if k and k != "unknown" and v:
            normalized[k] = v
    return dict(sorted(normalized.items()))


def context_relation(
    ctx_a: dict[str, str] | None,
    ctx_b: dict[str, str] | None,
) -> str:
    """Classify two context maps as 'same', 'disjoint', or 'specialized'."""
    norm_a = normalize_context_tags(ctx_a)
    norm_b = normalize_context_tags(ctx_b)
    if norm_a == norm_b:
        return "same"
    shared_keys = set(norm_a).intersection(norm_b)
    for key in shared_keys:
        if norm_a[key] != norm_b[key]:
            return "disjoint"
    return "specialized"


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_timestamp(
    value: str | None,
    *,
    default_ingest_iso: str | None = None,
) -> tuple[str | None, DatePrecision]:
    """Parse exact, partial, or missing dates into normalized UTC ISO-8601 + precision.

    Never invents exact calendar precision from ambiguous text like "recently".
    """
    if value is None:
        if default_ingest_iso is not None:
            parsed_default, _ = parse_timestamp(default_ingest_iso)
            if parsed_default is not None:
                return parsed_default, "inferred_ingest"
        return None, "missing"

    raw = value.strip()
    lowered = raw.lower()
    if lowered in _AMBIGUOUS_DATE_MARKERS:
        if default_ingest_iso is not None:
            parsed_default, _ = parse_timestamp(default_ingest_iso)
            if parsed_default is not None:
                return parsed_default, "inferred_ingest"
        return None, "missing"

    # Full ISO-8601 datetime or date (supports trailing Z)
    iso_candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return _format_utc(dt), "exact"
    except ValueError:
        pass

    if slash_match := _YMD_SLASH_RE.match(raw):
        year, month, day = (int(g) for g in slash_match.groups())
        try:
            dt = datetime(year, month, day, tzinfo=UTC)
            return _format_utc(dt), "exact"
        except ValueError:
            return None, "missing"

    if _YEAR_ONLY_RE.match(raw):
        year = int(raw)
        if 1900 <= year <= 2100:
            return _format_utc(datetime(year, 1, 1, tzinfo=UTC)), "approximate"

    if ym_match := _YEAR_MONTH_RE.match(raw):
        year, month = int(ym_match.group(1)), int(ym_match.group(2))
        try:
            return _format_utc(datetime(year, month, 1, tzinfo=UTC)), "approximate"
        except ValueError:
            return None, "missing"

    if my_match := _MONTH_YEAR_TEXT_RE.match(raw):
        month_num = _MONTH_NAMES.get(my_match.group(1).lower())
        year = int(my_match.group(2))
        if month_num and 1900 <= year <= 2100:
            return _format_utc(datetime(year, month_num, 1, tzinfo=UTC)), "approximate"

    if dmy_match := _DAY_MONTH_YEAR_TEXT_RE.match(raw):
        day = int(dmy_match.group(1))
        month_num = _MONTH_NAMES.get(dmy_match.group(2).lower())
        year = int(dmy_match.group(3))
        if month_num:
            try:
                return _format_utc(datetime(year, month_num, day, tzinfo=UTC)), "exact"
            except ValueError:
                return None, "missing"

    if mdy_match := _MONTH_DAY_YEAR_TEXT_RE.match(raw):
        month_num = _MONTH_NAMES.get(mdy_match.group(1).lower())
        day = int(mdy_match.group(2))
        year = int(mdy_match.group(3))
        if month_num:
            try:
                return _format_utc(datetime(year, month_num, day, tzinfo=UTC)), "exact"
            except ValueError:
                return None, "missing"

    if default_ingest_iso is not None:
        parsed_default, _ = parse_timestamp(default_ingest_iso)
        if parsed_default is not None:
            return parsed_default, "inferred_ingest"
    return None, "missing"


def parse_utc_datetime(iso_value: str | None) -> datetime | None:
    """Parse an already-normalized UTC ISO string into a timezone-aware datetime."""
    if not iso_value:
        return None
    normalized, precision = parse_timestamp(iso_value)
    if normalized is None or precision == "missing":
        return None
    return datetime.fromisoformat(normalized.replace("Z", "+00:00"))


def compare_timestamps(ts_a: str | None, ts_b: str | None) -> int | None:
    """Compare two timestamps: -1 if ts_a < ts_b, 0 if equal, 1 if ts_a > ts_b, else None."""
    dt_a = parse_utc_datetime(ts_a)
    dt_b = parse_utc_datetime(ts_b)
    if dt_a is None or dt_b is None:
        return None
    if dt_a < dt_b:
        return -1
    if dt_a > dt_b:
        return 1
    return 0


def is_valid_at(valid_from: str | None, valid_to: str | None, as_of: str) -> bool:
    """Evaluate half-open temporal validity [valid_from, valid_to) at timestamp `as_of`."""
    as_of_dt = parse_utc_datetime(as_of)
    if as_of_dt is None:
        return False
    start_dt = parse_utc_datetime(valid_from)
    end_dt = parse_utc_datetime(valid_to)
    if start_dt is not None and as_of_dt < start_dt:
        return False
    return not (end_dt is not None and as_of_dt >= end_dt)


def compute_confidence(
    source_trust: float,
    extraction_confidence: float,
    decision_confidence: float,
    *,
    corroborations: int = 0,
    contradictions: int = 0,
) -> float:
    """Deterministically compute clamped [0.0, 1.0] memory confidence."""
    base = 0.50 * source_trust + 0.25 * extraction_confidence + 0.25 * decision_confidence
    adjusted = base + (0.05 * corroborations) - (0.12 * contradictions)
    clamped = max(0.0, min(1.0, adjusted))
    return round(clamped, 4)
