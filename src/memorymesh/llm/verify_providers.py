"""Verify configured LLM provider keys and query live available model IDs.

Security rule: NEVER read, print, echo, or log `.env` file contents or API key values.
Prints only provider names, key present/absent status, query status, and model IDs.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass

import httpx
from google import genai

from memorymesh.config import ProviderConfig, Settings, get_settings


@dataclass(frozen=True)
class ProviderVerificationResult:
    """Sanitized result of querying a provider's live model catalog."""

    provider: str
    key_present: bool
    status: str
    models: list[str]
    error_detail: str | None = None


def _list_gemini_models(api_key: str) -> list[str]:
    """Query Gemini available models using the official google-genai SDK."""
    client = genai.Client(api_key=api_key)
    model_ids: list[str] = []
    for model in client.models.list():
        name = getattr(model, "name", None)
        if isinstance(name, str) and name:
            model_ids.append(name.removeprefix("models/"))
    return sorted(set(model_ids))


def _extract_model_ids(payload: object) -> list[str]:
    """Extract model IDs from OpenAI-compatible or catalog JSON payloads."""
    items: list[object] = []
    if isinstance(payload, dict):
        raw_data = payload.get("data")
        if isinstance(raw_data, list):
            items = raw_data
        elif isinstance(payload.get("models"), list):
            items = payload["models"]
    elif isinstance(payload, list):
        items = payload

    model_ids: list[str] = []
    for item in items:
        if isinstance(item, dict):
            model_id = item.get("id") or item.get("name")
            if isinstance(model_id, str) and model_id.strip():
                model_ids.append(model_id.strip())
    return sorted(set(model_ids))


def _list_openai_compat_models(
    provider: ProviderConfig,
    api_key: str,
    timeout_seconds: float,
) -> tuple[str, list[str], str | None]:
    """Query `/models` (or official GitHub Models catalog with REST headers) via httpx."""
    if not provider.base_url:
        return "ERROR", [], "Missing base_url"

    base = provider.base_url.rstrip("/")
    if provider.name == "github_models":
        candidate_urls = [
            "https://models.github.ai/catalog/models",
            "https://api.github.com/catalog/models",
            f"{base}/models",
        ]
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
    else:
        candidate_urls = [f"{base}/models"]
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        }

    errors_seen: list[str] = []
    saw_ok_stub = False
    with httpx.Client(timeout=timeout_seconds, follow_redirects=True) as client:
        for url in candidate_urls:
            try:
                response = client.get(url, headers=headers)
            except httpx.HTTPError as exc:
                errors_seen.append(f"{url}: {type(exc).__name__}")
                continue

            if response.status_code == 200:
                try:
                    payload = response.json()
                except json.JSONDecodeError:
                    preview = response.text.strip()
                    if preview == "OK":
                        saw_ok_stub = True
                    ctype = response.headers.get("content-type", "unknown")
                    errors_seen.append(f"{url}: Invalid JSON (HTTP 200 {ctype})")
                    continue
                return "OK", _extract_model_ids(payload), None

            errors_seen.append(f"{url}: HTTP {response.status_code}")

    if provider.name == "github_models" and saw_ok_stub:
        return (
            "ERROR",
            [],
            "GitHub Models retired (July 30, 2026); catalog returns non-JSON 'OK' stub (0 models)",
        )
    if len(errors_seen) == 1 and "Invalid JSON" in errors_seen[0]:
        return "ERROR", [], "Invalid JSON from /models"
    return "ERROR", [], "; ".join(errors_seen) or "Unknown error"


def verify_provider(provider: ProviderConfig, settings: Settings) -> ProviderVerificationResult:
    """Verify a single provider without leaking secret values."""
    api_key = settings.get_secret_value(provider.api_key_env_var)
    if api_key is None:
        return ProviderVerificationResult(
            provider=provider.name,
            key_present=False,
            status="SKIPPED",
            models=[],
            error_detail="key absent",
        )

    if provider.provider_type == "gemini":
        try:
            models = _list_gemini_models(api_key)
            return ProviderVerificationResult(
                provider=provider.name,
                key_present=True,
                status="OK",
                models=models,
            )
        except Exception as exc:  # noqa: BLE001
            return ProviderVerificationResult(
                provider=provider.name,
                key_present=True,
                status="ERROR",
                models=[],
                error_detail=type(exc).__name__,
            )

    status, models, error_detail = _list_openai_compat_models(
        provider=provider,
        api_key=api_key,
        timeout_seconds=settings.MEMORYMESH_DEFAULT_TIMEOUT_SECONDS,
    )
    return ProviderVerificationResult(
        provider=provider.name,
        key_present=True,
        status=status,
        models=models,
        error_detail=error_detail,
    )


def verify_all(
    settings: Settings | None = None,
    *,
    provider_name: str | None = None,
) -> list[ProviderVerificationResult]:
    """Verify all providers (or a single named provider) registered in Settings."""
    resolved = settings or get_settings()
    registry = resolved.get_provider_registry()
    if provider_name is not None:
        matched = [p for p in registry if p.name == provider_name]
        if not matched:
            known = ", ".join(p.name for p in registry)
            raise ValueError(f"Unknown provider '{provider_name}'. Known: {known}")
        registry = matched
    return [verify_provider(p, resolved) for p in registry]


def format_verification_report(
    results: list[ProviderVerificationResult],
    *,
    limit_per_provider: int | None = 40,
) -> str:
    """Format sanitized verification output containing only provider, key flag, and model IDs."""
    lines: list[str] = ["Provider Model Verification Report:"]
    for res in results:
        key_state = "present" if res.key_present else "absent"
        header = f"- {res.provider} | key={key_state} | status={res.status}"
        if res.error_detail and res.status != "OK":
            header += f" ({res.error_detail})"
        if res.models:
            header += f" | models_count={len(res.models)}"
        elif res.status != "OK":
            header += " | models_count=0"
        lines.append(header)
        shown = res.models if limit_per_provider is None else res.models[:limit_per_provider]
        for model_id in shown:
            lines.append(f"    * {model_id}")
        if limit_per_provider is not None and len(res.models) > limit_per_provider:
            lines.append(
                f"    ... ({len(res.models) - limit_per_provider} more; "
                f"pass --provider {res.provider} for full list)"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for provider model verification."""
    parser = argparse.ArgumentParser(description="Verify configured provider keys and model IDs.")
    parser.add_argument(
        "--provider",
        default=None,
        help="Verify a single provider and print its full model list.",
    )
    args = parser.parse_args(argv)
    results = verify_all(provider_name=args.provider)
    limit = None if args.provider is not None else 40
    print(format_verification_report(results, limit_per_provider=limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
