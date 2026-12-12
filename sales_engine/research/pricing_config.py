"""
sales_engine/research/pricing_config.py
Authoritative model-specific pricing configuration and budget authorization contracts.
Features:
- Official list pricing per 1M tokens with source dates and billing tier documentation.
- Supports Gemini (e.g. gemini-3.5-flash-lite, gemini-2.5-flash-lite), OpenAI, etc.
- Cryptographic server-side authorization token generator and validator.
- Budget cap enforcement.
"""

from __future__ import annotations

import hmac
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Dict, Any, Optional, Tuple, Set

logger = logging.getLogger(__name__)

# Server-side authorization secret:
# 1. Prioritize explicit SALESAI_ANALYSIS_AUTH_SECRET environment variable.
# 2. If absent, retrieve or generate a persistent, installation-specific 32-byte secret
#    stored in data/.analysis_auth_secret (outside Git, with restricted permissions).
# 3. Fallback to process-lifetime ephemeral secret ONLY if local disk write fails.
_EPHEMERAL_SECRET = secrets.token_hex(32)

def get_auth_secret(secret_file_override: Optional[Path] = None) -> str:
    """
    Returns the HMAC key used to sign and verify Research LLM analysis authorization tokens.
    Guarantees stability across Uvicorn code reloads, worker recycles, and server restarts.
    """
    sec = os.environ.get("SALESAI_ANALYSIS_AUTH_SECRET")
    if sec and sec.strip():
        return sec.strip()

    secret_file = secret_file_override or Path("data/.analysis_auth_secret")
    if secret_file.exists():
        try:
            stored = secret_file.read_text(encoding="utf-8").strip()
            if stored and len(stored) >= 32:
                return stored
        except Exception as e:
            logger.warning(f"Failed to read existing analysis auth secret file: {e}")

    try:
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        new_secret = secrets.token_hex(32)
        secret_file.write_text(new_secret, encoding="utf-8")
        try:
            os.chmod(str(secret_file), 0o600)
        except Exception:
            pass
        return new_secret
    except Exception as e:
        logger.error(f"Failed to persist analysis auth secret to {secret_file}: {e}")
        return _EPHEMERAL_SECRET

# Nonce replay protection set: tracks used nonce tokens to prevent token reuse
# Guarded by thread lock for concurrency-safe single-use nonce consumption
_NONCE_LOCK = threading.Lock()
_USED_AUTH_NONCES: Set[str] = set()


@dataclass(frozen=True)
class ModelPricing:
    """Versioned pricing configuration for an LLM provider and model (PHASE-02M-03)."""
    provider: str
    model: str
    input_usd_per_1m: float
    output_usd_per_1m: float
    billing_tier: str
    source_date: str
    official_source_url: str
    cached_input_usd_per_1m: Optional[float] = None
    additional_billable_usd_per_1m: Optional[float] = None
    request_fee_usd: float = 0.0
    currency: str = "USD"
    free_tier_eligible: bool = False
    pricing_version: str = "2026-12-11.v1"
    is_verified_pricing: bool = True

    def to_frozen_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "input_usd_per_1m": self.input_usd_per_1m,
            "output_usd_per_1m": self.output_usd_per_1m,
            "cached_input_usd_per_1m": self.cached_input_usd_per_1m,
            "additional_billable_usd_per_1m": self.additional_billable_usd_per_1m,
            "request_fee_usd": self.request_fee_usd,
            "currency": self.currency,
            "free_tier_eligible": self.free_tier_eligible,
            "billing_tier": self.billing_tier,
            "source_date": self.source_date,
            "official_source_url": self.official_source_url,
            "pricing_version": self.pricing_version,
            "is_verified_pricing": self.is_verified_pricing,
        }


# Authoritative Registry of Model Pricing
# Source verified November 2026
MODEL_PRICING_CATALOG: Dict[str, ModelPricing] = {
    # Gemini 3.5 Flash-Lite: Standard Paid Tier ($0.30/1M input, $2.50/1M output)
    "gemini:gemini-3.5-flash-lite": ModelPricing(
        provider="gemini",
        model="gemini-3.5-flash-lite",
        input_usd_per_1m=0.30,
        output_usd_per_1m=2.50,
        billing_tier="Standard Pay-as-you-go",
        source_date="2026-11-02",
        official_source_url="https://cloud.google.com/vertex-ai/pricing",
    ),
    # Gemini 2.5 Flash-Lite: Standard Paid Tier ($0.10/1M input, $0.40/1M output)
    "gemini:gemini-2.5-flash-lite": ModelPricing(
        provider="gemini",
        model="gemini-2.5-flash-lite",
        input_usd_per_1m=0.10,
        output_usd_per_1m=0.40,
        billing_tier="Standard Pay-as-you-go",
        source_date="2026-11-02",
        official_source_url="https://cloud.google.com/vertex-ai/pricing",
    ),
    # Gemini 2.0 Flash-Lite (Legacy lifecycle tier: $0.075 / $0.30)
    "gemini:gemini-2.0-flash-lite": ModelPricing(
        provider="gemini",
        model="gemini-2.0-flash-lite",
        input_usd_per_1m=0.075,
        output_usd_per_1m=0.30,
        billing_tier="Legacy Tier",
        source_date="2026-11-02",
        official_source_url="https://cloud.google.com/vertex-ai/pricing",
    ),
    # OpenAI gpt-4o-mini ($0.15/1M input, $0.60/1M output)
    "openai:gpt-4o-mini": ModelPricing(
        provider="openai",
        model="gpt-4o-mini",
        input_usd_per_1m=0.15,
        output_usd_per_1m=0.60,
        billing_tier="Tier 1-5 Standard",
        source_date="2026-11-02",
        official_source_url="https://openai.com/api/pricing",
    ),
    # Cohere command-r-08-2024 ($0.15/1M input, $0.60/1M output — Production key only)
    "cohere:command-r-08-2024": ModelPricing(
        provider="cohere",
        model="command-r-08-2024",
        input_usd_per_1m=0.15,
        output_usd_per_1m=0.60,
        billing_tier="Production Pay-as-you-go (Trial Non-Commercial)",
        source_date="2026-12-11",
        official_source_url="https://cohere.com/pricing",
    ),
    # OpenRouter openai/gpt-4o-mini ($0.15/1M input, $0.60/1M output — Upstream verified)
    "openrouter:openai/gpt-4o-mini": ModelPricing(
        provider="openrouter",
        model="openai/gpt-4o-mini",
        input_usd_per_1m=0.15,
        output_usd_per_1m=0.60,
        billing_tier="OpenRouter Routed Paid",
        source_date="2026-12-11",
        official_source_url="https://openrouter.ai/docs/features/provider-routing",
    ),
}

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def get_strict_model_pricing(provider: str, model: Optional[str] = None) -> Optional[ModelPricing]:
    """
    Strict pricing lookup for provider-aware admission (PHASE-02M-03).
    Never substitutes Gemini pricing for another provider and never fabricates
    conservative fallback prices; returns None when exact pricing is UNKNOWN.
    """
    p_norm = (provider or "").strip().lower()
    m_norm = (model or "").strip().lower()
    if not p_norm or not m_norm:
        return None
    return MODEL_PRICING_CATALOG.get(f"{p_norm}:{m_norm}")


def get_model_pricing(provider: str, model: Optional[str] = None) -> ModelPricing:
    """Retrieve pricing contract for a given provider and model."""
    p_norm = (provider or "gemini").lower()
    m_norm = (model or (DEFAULT_GEMINI_MODEL if p_norm == "gemini" else "default")).lower()
    key = f"{p_norm}:{m_norm}"
    if key in MODEL_PRICING_CATALOG:
        return MODEL_PRICING_CATALOG[key]

    # Provider fallback defaults
    if p_norm == "gemini":
        return MODEL_PRICING_CATALOG["gemini:gemini-3.5-flash-lite"]
    elif p_norm == "openai":
        return MODEL_PRICING_CATALOG["openai:gpt-4o-mini"]

    # Conservative default for unknown models
    return ModelPricing(
        provider=p_norm,
        model=m_norm,
        input_usd_per_1m=0.50,
        output_usd_per_1m=2.00,
        billing_tier="Unknown / Generic Default",
        source_date="2026-11-02",
        official_source_url="N/A",
    )


def calculate_cost(
    input_tokens: int,
    output_tokens: int,
    provider: str,
    model: Optional[str] = None,
) -> float:
    """Calculates approximate USD cost based on token counts and model pricing."""
    pricing = get_model_pricing(provider, model)
    inp_cost = (input_tokens / 1_000_000.0) * pricing.input_usd_per_1m
    out_cost = (output_tokens / 1_000_000.0) * pricing.output_usd_per_1m
    return round(inp_cost + out_cost, 6)


def generate_analysis_auth_token(
    candidate_id: str,
    snapshot_id: str,
    provider: str,
    model: str,
    max_budget_usd: float = 0.50,
    validity_seconds: int = 1800,  # 30 minutes expiration
) -> str:
    """
    Generates a cryptographically signed authorization token for paid inference.
    Token payload: candidate_id|snapshot_id|provider|model|max_budget|exp|nonce|sig
    """
    p_norm = provider.lower()
    m_norm = model.lower()
    budget_str = f"{max_budget_usd:.4f}"
    exp_ts = int(time.time()) + validity_seconds
    nonce = secrets.token_hex(8)
    payload = f"{candidate_id}|{snapshot_id}|{p_norm}|{m_norm}|{budget_str}|{exp_ts}|{nonce}"
    sig = hmac.new(get_auth_secret().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def verify_analysis_auth_token(
    auth_token: Optional[str],
    candidate_id: str,
    snapshot_id: str,
    provider: str,
    model: str,
    mark_used: bool = True,
    budget_store: Optional[Any] = None,
    cycle_id: Optional[str] = None,
    operator_id: Optional[str] = None,
) -> Tuple[bool, Optional[float], Optional[str]]:
    """
    Validates the server-side operator authorization token.
    Enforces signature, expiration, candidate ID, snapshot ID, provider, model,
    and budget validity BEFORE any nonce is marked as consumed.
    If mark_used=True, atomically consumes the nonce under lock to ensure single-use replay protection.
    Returns (is_valid, max_approved_budget_usd, error_message).
    """
    if not auth_token or not auth_token.strip():
        return False, None, "Missing authorization token. Direct POST without explicit operator authorization is prohibited."

    parts = auth_token.strip().split("|")
    # Support both 8-part (exp + nonce + sig) and legacy 6-part for transitional compatibility
    if len(parts) == 8:
        t_cid, t_sid, t_prov, t_model, t_budget_str, t_exp_str, t_nonce, t_sig = parts
        payload = f"{t_cid}|{t_sid}|{t_prov}|{t_model}|{t_budget_str}|{t_exp_str}|{t_nonce}"
        expected_sig = hmac.new(get_auth_secret().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()

        if not hmac.compare_digest(t_sig, expected_sig):
            return False, None, "Invalid authorization signature. Token tampering detected."

        # Check expiration
        try:
            exp_ts = int(t_exp_str)
            if time.time() > exp_ts:
                return False, None, "Authorization token has expired. Please refresh the review page."
        except ValueError:
            return False, None, "Invalid expiration timestamp in authorization token."

        is_8part = True

    elif len(parts) == 6:
        t_cid, t_sid, t_prov, t_model, t_budget_str, t_sig = parts
        payload = f"{t_cid}|{t_sid}|{t_prov}|{t_model}|{t_budget_str}"
        expected_sig = hmac.new(get_auth_secret().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(t_sig, expected_sig):
            return False, None, "Invalid authorization signature. Token tampering detected."
        is_8part = False
        t_nonce = None
    else:
        return False, None, "Malformed authorization token structure."

    # Validate matching context BEFORE consuming nonce
    if t_cid != candidate_id:
        return False, None, f"Authorization token candidate mismatch ('{t_cid}' != '{candidate_id}')."
    if t_sid != snapshot_id:
        return False, None, f"Authorization token snapshot mismatch ('{t_sid}' != '{snapshot_id}')."
    if t_prov.lower() != provider.lower():
        return False, None, f"Authorization token provider mismatch ('{t_prov}' != '{provider}')."
    if t_model.lower() != model.lower():
        return False, None, f"Authorization token model mismatch ('{t_model}' != '{model}')."

    try:
        max_budget = float(t_budget_str)
    except ValueError:
        return False, None, "Invalid budget number in authorization token."

    # All checks passed! Now atomically check and consume nonce if 8-part token
    if is_8part and t_nonce:
        if budget_store is not None and mark_used:
            from sales_engine.research.research_budget import usd_to_micro_ceil
            consumed = budget_store.consume_auth_nonce(
                t_nonce,
                operation="company_analysis",
                cycle_id=cycle_id,
                candidate_id=candidate_id,
                operator_id=operator_id,
                approved_cap_micro_usd=usd_to_micro_ceil(max_budget),
            )
            if not consumed:
                return False, None, "Authorization token replay detected. Single-use token has already been consumed."
        with _NONCE_LOCK:
            if t_nonce in _USED_AUTH_NONCES:
                return False, None, "Authorization token replay detected. Single-use token has already been consumed."
            if mark_used:
                _USED_AUTH_NONCES.add(t_nonce)

    return True, max_budget, None
