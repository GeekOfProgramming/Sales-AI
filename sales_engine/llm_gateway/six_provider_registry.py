"""
sales_engine/llm_gateway/six_provider_registry.py
PHASE-02M-02: Unified Six-Provider Registry, Model Capability Catalog,
Commercial/Entitlement Admission Gates, and Independent Provider Cooldowns.

Reuses existing LLMProviderGateway, ProviderRegistry, OpenAIProvider,
CohereProvider, GeminiCooldownRegistry, BudgetLedger, and ResearchBudgetStore.
Zero live API calls, zero credential exposure, zero automatic fallback.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple

from sales_engine.llm_gateway.config import GatewayConfig
from sales_engine.llm_gateway.errors import (
    LLMInvalidRequestError,
    LLMInvalidSchemaError,
    LLMNotConfiguredError,
    LLMPermissionError,
)
from sales_engine.llm_gateway.gemini_reliability import (
    GLOBAL_GEMINI_COOLDOWN,
    GeminiCooldownRegistry,
    build_cooldown_scope_key,
)
from sales_engine.llm_gateway.interface import LLMProviderGateway
from sales_engine.llm_gateway.providers.cohere_provider import CohereProvider
from sales_engine.llm_gateway.providers.openai_provider import OpenAIProvider
from sales_engine.llm_gateway.registry import ProviderRegistry


class ProviderTransport(str, Enum):
    OPENAI_COMPATIBLE = "openai_compatible"
    COHERE_V2 = "cohere_v2"
    GEMINI_NATIVE = "gemini_native"  # Prepared explicit transport (no silent switching)


class EntitlementStatus(str, Enum):
    OPERATIONAL_BASELINE = "OPERATIONAL_BASELINE"  # Existing operational Gemini baseline
    OWNER_VERIFICATION_REQUIRED = "OWNER_VERIFICATION_REQUIRED"
    VERIFIED_PAID = "VERIFIED_PAID"
    VERIFIED_FREE_TIER = "VERIFIED_FREE_TIER"
    VERIFIED_TRIAL_NON_COMMERCIAL = "VERIFIED_TRIAL_NON_COMMERCIAL"
    UNKNOWN = "UNKNOWN"


class CommercialEligibility(str, Enum):
    PERMITTED_WHEN_VERIFIED = "PERMITTED_WHEN_VERIFIED"
    BLOCKED_TRIAL_NON_COMMERCIAL = "BLOCKED_TRIAL_NON_COMMERCIAL"
    BLOCKED_EVALUATION_ONLY = "BLOCKED_EVALUATION_ONLY"
    BLOCKED_UPSTREAM_POLICY_REQUIRED = "BLOCKED_UPSTREAM_POLICY_REQUIRED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ProviderSpec:
    provider_id: str
    display_name: str
    env_var: str
    default_transport: ProviderTransport
    supported_transports: Tuple[ProviderTransport, ...]
    base_url: str
    allowed_hosts: frozenset
    implementation_status: str  # IMPLEMENTED / MOCK_VERIFIED / LIVE_VERIFICATION_PENDING / COMMERCIAL_ACTIVATION_BLOCKED
    commercial_blocker: Optional[str] = None


@dataclass(frozen=True)
class ModelCapabilitySpec:
    provider_id: str
    model_id: str
    transport: ProviderTransport
    supports_text: bool = True
    supports_json_mode: Optional[bool] = None       # None == UNKNOWN
    supports_json_schema: Optional[bool] = None     # None == UNKNOWN
    context_window: Optional[int] = None            # None == UNKNOWN
    max_output_tokens: Optional[int] = None         # None == UNKNOWN
    supported_tasks: Tuple[str, ...] = ("company_research_13_field_extraction", "discovery_analysis")
    input_usd_per_1m: Optional[float] = None        # None == UNKNOWN (blocks live dispatch)
    output_usd_per_1m: Optional[float] = None       # None == UNKNOWN (blocks live dispatch)
    pricing_source_date: Optional[str] = None
    pricing_source_url: Optional[str] = None
    entitlement_status: EntitlementStatus = EntitlementStatus.OWNER_VERIFICATION_REQUIRED
    commercial_eligibility: CommercialEligibility = CommercialEligibility.PERMITTED_WHEN_VERIFIED
    data_privacy_note: str = ""
    openrouter_privacy_required: bool = False


# ---------------------------------------------------------------------------
# 1. Explicit Six-Provider Registry (No Competing Gateway)
# ---------------------------------------------------------------------------

SIX_PROVIDER_SPECS: Dict[str, ProviderSpec] = {
    "gemini": ProviderSpec(
        provider_id="gemini",
        display_name="Google Gemini",
        env_var="GEMINI_API_KEY",
        default_transport=ProviderTransport.OPENAI_COMPATIBLE,
        supported_transports=(ProviderTransport.OPENAI_COMPATIBLE, ProviderTransport.GEMINI_NATIVE),
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts=frozenset({"generativelanguage.googleapis.com"}),
        implementation_status="IMPLEMENTED",
    ),
    "groq": ProviderSpec(
        provider_id="groq",
        display_name="GroqCloud",
        env_var="GROQ_API_KEY",
        default_transport=ProviderTransport.OPENAI_COMPATIBLE,
        supported_transports=(ProviderTransport.OPENAI_COMPATIBLE,),
        base_url="https://api.groq.com/openai/v1",
        allowed_hosts=frozenset({"api.groq.com"}),
        implementation_status="LIVE_VERIFICATION_PENDING",
    ),
    "openai": ProviderSpec(
        provider_id="openai",
        display_name="OpenAI",
        env_var="OPENAI_API_KEY",
        default_transport=ProviderTransport.OPENAI_COMPATIBLE,
        supported_transports=(ProviderTransport.OPENAI_COMPATIBLE,),
        base_url="https://api.openai.com/v1",
        allowed_hosts=frozenset({"api.openai.com"}),
        implementation_status="LIVE_VERIFICATION_PENDING",
    ),
    "openrouter": ProviderSpec(
        provider_id="openrouter",
        display_name="OpenRouter",
        env_var="OPENROUTER_API_KEY",
        default_transport=ProviderTransport.OPENAI_COMPATIBLE,
        supported_transports=(ProviderTransport.OPENAI_COMPATIBLE,),
        base_url="https://openrouter.ai/api/v1",
        allowed_hosts=frozenset({"openrouter.ai"}),
        implementation_status="LIVE_VERIFICATION_PENDING",
    ),
    "cohere": ProviderSpec(
        provider_id="cohere",
        display_name="Cohere",
        env_var="COHERE_API_KEY",
        default_transport=ProviderTransport.COHERE_V2,
        supported_transports=(ProviderTransport.COHERE_V2,),
        base_url="https://api.cohere.com/v2",
        allowed_hosts=frozenset({"api.cohere.com"}),
        implementation_status="COMMERCIAL_ACTIVATION_BLOCKED",
        commercial_blocker="Cohere Trial keys (1,000 calls/mo, 20 RPM) are non-commercial only; Production key verification required.",
    ),
    "nvidia": ProviderSpec(
        provider_id="nvidia",
        display_name="NVIDIA NIM",
        env_var="NVIDIA_API_KEY",
        default_transport=ProviderTransport.OPENAI_COMPATIBLE,
        supported_transports=(ProviderTransport.OPENAI_COMPATIBLE,),
        base_url="https://integrate.api.nvidia.com/v1",
        allowed_hosts=frozenset({"integrate.api.nvidia.com"}),
        implementation_status="COMMERCIAL_ACTIVATION_BLOCKED",
        commercial_blocker="NVIDIA free hosted NIM tier prohibits commercial/production use; NVIDIA AI Enterprise license or paid partner required.",
    ),
}


# ---------------------------------------------------------------------------
# 2. Candidate Model Capability Catalog (02M-01 Shortlist — Entitlements Explicit)
# ---------------------------------------------------------------------------

MODEL_CAPABILITY_CATALOG: Dict[str, ModelCapabilitySpec] = {
    "gemini:gemini-3.5-flash-lite": ModelCapabilitySpec(
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        transport=ProviderTransport.OPENAI_COMPATIBLE,
        supports_json_mode=True,
        supports_json_schema=True,
        context_window=1_000_000,
        max_output_tokens=65_536,
        input_usd_per_1m=0.30,
        output_usd_per_1m=2.50,
        pricing_source_date="2026-11-02",
        pricing_source_url="https://cloud.google.com/vertex-ai/pricing",
        entitlement_status=EntitlementStatus.OPERATIONAL_BASELINE,
        commercial_eligibility=CommercialEligibility.PERMITTED_WHEN_VERIFIED,
        data_privacy_note="Paid API tier: no training on prompts; 55-day abuse monitoring log.",
    ),
    "gemini:gemini-2.5-flash-lite": ModelCapabilitySpec(
        provider_id="gemini",
        model_id="gemini-2.5-flash-lite",
        transport=ProviderTransport.OPENAI_COMPATIBLE,
        supports_json_mode=True,
        supports_json_schema=True,
        context_window=1_000_000,
        max_output_tokens=65_536,
        input_usd_per_1m=0.10,
        output_usd_per_1m=0.40,
        pricing_source_date="2026-12-11",
        pricing_source_url="https://ai.google.dev/gemini-api/docs/models",
        entitlement_status=EntitlementStatus.OPERATIONAL_BASELINE,
        commercial_eligibility=CommercialEligibility.PERMITTED_WHEN_VERIFIED,
        data_privacy_note="Paid API tier: no training; free AI Studio tier may train.",
    ),
    "openai:gpt-4o-mini": ModelCapabilitySpec(
        provider_id="openai",
        model_id="gpt-4o-mini",
        transport=ProviderTransport.OPENAI_COMPATIBLE,
        supports_json_mode=True,
        supports_json_schema=True,
        context_window=128_000,
        max_output_tokens=16_384,
        input_usd_per_1m=0.15,
        output_usd_per_1m=0.60,
        pricing_source_date="2026-12-11",
        pricing_source_url="https://openai.com/api/pricing",
        entitlement_status=EntitlementStatus.OWNER_VERIFICATION_REQUIRED,
        commercial_eligibility=CommercialEligibility.PERMITTED_WHEN_VERIFIED,
        data_privacy_note="No training on API data by default; 30-day transient abuse log.",
    ),
    "openai:gpt-4.1-mini": ModelCapabilitySpec(
        provider_id="openai",
        model_id="gpt-4.1-mini",
        transport=ProviderTransport.OPENAI_COMPATIBLE,
        supports_json_mode=True,
        supports_json_schema=True,
        context_window=1_000_000,
        max_output_tokens=32_768,
        input_usd_per_1m=0.40,
        output_usd_per_1m=None,  # UNKNOWN until verified -> blocks live admission
        pricing_source_date="2026-12-11",
        pricing_source_url="https://platform.openai.com/docs/models",
        entitlement_status=EntitlementStatus.OWNER_VERIFICATION_REQUIRED,
        commercial_eligibility=CommercialEligibility.PERMITTED_WHEN_VERIFIED,
        data_privacy_note="No training on API data by default.",
    ),
    "groq:llama-3.3-70b-versatile": ModelCapabilitySpec(
        provider_id="groq",
        model_id="llama-3.3-70b-versatile",
        transport=ProviderTransport.OPENAI_COMPATIBLE,
        supports_json_mode=True,
        supports_json_schema=True,
        context_window=128_000,
        max_output_tokens=32_768,
        input_usd_per_1m=None,  # UNKNOWN until owner verifies current Groq SKU pricing
        output_usd_per_1m=None,
        pricing_source_date="2026-12-11",
        pricing_source_url="https://console.groq.com/docs/models",
        entitlement_status=EntitlementStatus.OWNER_VERIFICATION_REQUIRED,
        commercial_eligibility=CommercialEligibility.PERMITTED_WHEN_VERIFIED,
        data_privacy_note="Default no-retention for inference; up to 30d troubleshooting/abuse log.",
    ),
    "openrouter:openai/gpt-4o-mini": ModelCapabilitySpec(
        provider_id="openrouter",
        model_id="openai/gpt-4o-mini",
        transport=ProviderTransport.OPENAI_COMPATIBLE,
        supports_json_mode=True,
        supports_json_schema=True,
        context_window=128_000,
        max_output_tokens=16_384,
        input_usd_per_1m=0.15,
        output_usd_per_1m=0.60,
        pricing_source_date="2026-12-11",
        pricing_source_url="https://openrouter.ai/docs/features/provider-routing",
        entitlement_status=EntitlementStatus.OWNER_VERIFICATION_REQUIRED,
        commercial_eligibility=CommercialEligibility.PERMITTED_WHEN_VERIFIED,
        data_privacy_note="Requires allow_fallbacks=false, require_parameters=true, data_collection=deny.",
        openrouter_privacy_required=True,
    ),
    "cohere:command-r-08-2024": ModelCapabilitySpec(
        provider_id="cohere",
        model_id="command-r-08-2024",
        transport=ProviderTransport.COHERE_V2,
        supports_json_mode=True,
        supports_json_schema=True,
        context_window=128_000,
        max_output_tokens=4_096,
        input_usd_per_1m=0.15,
        output_usd_per_1m=0.60,
        pricing_source_date="2026-12-11",
        pricing_source_url="https://cohere.com/pricing",
        entitlement_status=EntitlementStatus.OWNER_VERIFICATION_REQUIRED,
        commercial_eligibility=CommercialEligibility.BLOCKED_TRIAL_NON_COMMERCIAL,
        data_privacy_note="Trial keys non-commercial; Production keys governed by ISO 27001 / enterprise terms.",
    ),
    "nvidia:meta/llama-3.3-70b-instruct": ModelCapabilitySpec(
        provider_id="nvidia",
        model_id="meta/llama-3.3-70b-instruct",
        transport=ProviderTransport.OPENAI_COMPATIBLE,
        supports_json_mode=True,
        supports_json_schema=None,  # UNKNOWN per NIM container -> blocks strict schema live admission
        context_window=128_000,
        max_output_tokens=None,
        input_usd_per_1m=None,
        output_usd_per_1m=None,
        pricing_source_date="2026-12-11",
        pricing_source_url="https://build.nvidia.com",
        entitlement_status=EntitlementStatus.OWNER_VERIFICATION_REQUIRED,
        commercial_eligibility=CommercialEligibility.BLOCKED_EVALUATION_ONLY,
        data_privacy_note="Free hosted NIM tier prohibits commercial/production use.",
    ),
}


# ---------------------------------------------------------------------------
# 3. Independent Multi-Provider Cooldown Registry (Isolated per Provider)
# ---------------------------------------------------------------------------

class MultiProviderCooldownManager:
    """
    Maintains independent cooldown & recovery-probe coordination scoped by
    (provider_id, model, sha256_prefix(api_key)).
    Reuses GLOBAL_GEMINI_COOLDOWN for 'gemini' so Commit 69 behavior is 100% preserved,
    while isolating Groq, OpenAI, OpenRouter, Cohere, and NVIDIA independently.
    """

    def __init__(self) -> None:
        self._registries: Dict[str, GeminiCooldownRegistry] = {
            "gemini": GLOBAL_GEMINI_COOLDOWN,
        }

    def get_registry(self, provider_id: str) -> GeminiCooldownRegistry:
        pid = (provider_id or "gemini").lower()
        if pid not in self._registries:
            self._registries[pid] = GeminiCooldownRegistry()
        return self._registries[pid]

    def scope_key(self, provider_id: str, model: str, api_key: str) -> str:
        return build_cooldown_scope_key(provider_id.lower(), model, api_key)

    def clear_all(self) -> None:
        for reg in self._registries.values():
            reg.clear()


GLOBAL_MULTI_PROVIDER_COOLDOWN = MultiProviderCooldownManager()


# ---------------------------------------------------------------------------
# 4. Fail-Closed Admission Gate & Unified Gateway Builder
# ---------------------------------------------------------------------------

def get_provider_status_matrix() -> List[Dict[str, Any]]:
    """Read-only inventory of all 6 providers separating credential presence from activation."""
    rows: List[Dict[str, Any]] = []
    for pid, spec in SIX_PROVIDER_SPECS.items():
        cred_present = bool((os.environ.get(spec.env_var) or "").strip())
        models = [m for m in MODEL_CAPABILITY_CATALOG.values() if m.provider_id == pid]
        rows.append({
            "provider_id": pid,
            "display_name": spec.display_name,
            "env_var": spec.env_var,
            "credential_present": cred_present,  # Never exposes value
            "default_transport": spec.default_transport.value,
            "base_url": spec.base_url,
            "implementation_status": spec.implementation_status,
            "commercial_blocker": spec.commercial_blocker,
            "registered_models": [m.model_id for m in models],
        })
    return rows


def validate_provider_model_admission(
    provider_id: str,
    model_id: str,
    *,
    transport: Optional[ProviderTransport] = None,
    requires_json_schema: bool = True,
    allow_mock_unverified: bool = False,
) -> Tuple[bool, Optional[str], Optional[ModelCapabilitySpec]]:
    """
    Fail-closed admission check for explicit (provider_id, model_id, transport).
    Prevents:
      - Unregistered providers or unapproved models.
      - Silent transport switching.
      - Unknown required JSON Schema capability.
      - Unknown / unbounded pricing (never substitutes Gemini pricing for another provider).
      - Unverified account entitlements or non-commercial tiers (Cohere trial / NVIDIA eval)
        for live dispatch.
    """
    pid = (provider_id or "").strip().lower()
    if pid not in SIX_PROVIDER_SPECS:
        return False, f"Unregistered provider '{pid}'. Approved providers: {sorted(SIX_PROVIDER_SPECS.keys())}.", None

    pspec = SIX_PROVIDER_SPECS[pid]
    eff_transport = transport or pspec.default_transport
    if eff_transport not in pspec.supported_transports:
        return False, f"Transport '{eff_transport.value}' is not supported for provider '{pid}'.", None
    if eff_transport == ProviderTransport.GEMINI_NATIVE:
        return False, "Transport 'gemini_native' is prepared as an explicit contract only; no silent transport switching.", None

    key = f"{pid}:{model_id.strip()}"
    mspec = MODEL_CAPABILITY_CATALOG.get(key)
    if mspec is None:
        return False, f"Model '{model_id}' is not registered in the approved capability catalog for provider '{pid}'.", None

    if mspec.transport != eff_transport:
        return False, f"Requested transport '{eff_transport.value}' does not match model contract '{mspec.transport.value}'.", mspec

    if requires_json_schema and mspec.supports_json_schema is not True:
        return False, f"Model '{key}' has unknown or unsupported JSON Schema capability (refusing silent downgrade).", mspec

    if not allow_mock_unverified:
        if mspec.input_usd_per_1m is None or mspec.output_usd_per_1m is None:
            return False, f"Pricing for '{key}' is UNKNOWN; live dispatch blocked until verified pricing is configured.", mspec
        if mspec.commercial_eligibility in (
            CommercialEligibility.BLOCKED_TRIAL_NON_COMMERCIAL,
            CommercialEligibility.BLOCKED_EVALUATION_ONLY,
            CommercialEligibility.UNKNOWN,
        ):
            return False, f"Commercial activation blocked for '{key}': {pspec.commercial_blocker or mspec.commercial_eligibility.value}", mspec
        if mspec.entitlement_status not in (
            EntitlementStatus.OPERATIONAL_BASELINE,
            EntitlementStatus.VERIFIED_PAID,
            EntitlementStatus.VERIFIED_FREE_TIER,
        ):
            return False, f"Account entitlement for '{key}' is '{mspec.entitlement_status.value}'; owner verification required before live use.", mspec

    return True, None, mspec


def build_six_provider_gateway(
    provider_id: str = "gemini",
    model: Optional[str] = None,
    *,
    transport_kind: Optional[ProviderTransport] = None,
    api_key: Optional[str] = None,
    client: Optional[Any] = None,
    transport: Optional[Any] = None,
    requires_json_schema: bool = True,
    allow_mock_unverified: Optional[bool] = None,
) -> Tuple[LLMProviderGateway, str, ModelCapabilitySpec]:
    """
    Build an explicit, fail-closed LLMProviderGateway for any of the six providers.
    - Reuses CohereProvider for Cohere v2 native REST.
    - Reuses OpenAIProvider with strict host allowlist & provider-specific capabilities for the other 5.
    - Enforces admission gate (blocks unknown pricing/entitlement/commercial blockers for live calls;
      allows mocked transport/client tests when explicitly injected).
    """
    pid = (provider_id or "gemini").strip().lower()
    if pid not in SIX_PROVIDER_SPECS:
        raise LLMInvalidRequestError(
            message=f"Unsupported provider '{pid}'.",
            provider=pid,
        )

    pspec = SIX_PROVIDER_SPECS[pid]
    default_models = {
        "gemini": "gemini-3.5-flash-lite",
        "openai": "gpt-4o-mini",
        "groq": "llama-3.3-70b-versatile",
        "openrouter": "openai/gpt-4o-mini",
        "cohere": "command-r-08-2024",
        "nvidia": "meta/llama-3.3-70b-instruct",
    }
    target_model = (model or default_models[pid]).strip()
    is_mock_mode = bool(allow_mock_unverified) if allow_mock_unverified is not None else bool(client is not None or transport is not None)

    ok, err, mspec = validate_provider_model_admission(
        pid,
        target_model,
        transport=transport_kind,
        requires_json_schema=requires_json_schema,
        allow_mock_unverified=is_mock_mode,
    )
    if not ok or mspec is None:
        if "JSON Schema" in (err or ""):
            raise LLMInvalidSchemaError(message=err or "Schema unsupported", provider=pid)
        if "entitlement" in (err or "").lower() or "commercial" in (err or "").lower():
            raise LLMPermissionError(message=err or "Commercial/entitlement blocked", provider=pid)
        raise LLMNotConfiguredError(message=err or "Model admission rejected", provider=pid)

    reg = ProviderRegistry()
    if mspec.transport == ProviderTransport.COHERE_V2:
        prov = CohereProvider(
            provider_id="cohere",
            api_key=api_key,
            base_url=pspec.base_url,
            allowed_hosts=set(pspec.allowed_hosts),
            env_var=pspec.env_var,
            default_model=target_model,
            model_capabilities={
                target_model: {
                    "supports_json_schema": bool(mspec.supports_json_schema),
                    "supports_json_mode": bool(mspec.supports_json_mode),
                }
            },
            client=client,
            transport=transport,
        )
    else:
        caps: Dict[str, Any] = {
            "supports_structured_schema": bool(mspec.supports_json_schema),
            "supports_json_mode": bool(mspec.supports_json_mode),
            "require_strict_schema": bool(requires_json_schema),
        }
        if pid == "openrouter":
            caps["provider_fallbacks"] = False
            caps["openrouter_require_parameters"] = True
            caps["openrouter_data_collection"] = "deny"
        prov = OpenAIProvider(
            provider_id=pid,
            api_key=api_key,
            base_url=pspec.base_url,
            allowed_hosts=set(pspec.allowed_hosts),
            env_var=pspec.env_var,
            default_model=target_model,
            model_capabilities={target_model: caps},
            client=client,
            transport=transport,
        )
    reg.register(prov)

    config = GatewayConfig(
        enabled=True,
        default_provider=pid,
        default_model=target_model,
        default_timeout_seconds=60.0,
        max_request_chars=150_000,
    )
    return LLMProviderGateway(registry=reg, config=config), target_model, mspec
