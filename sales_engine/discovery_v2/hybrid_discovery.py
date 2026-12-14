"""
sales_engine/discovery_v2/hybrid_discovery.py
PHASE-02F-02: Hybrid & AI-Assisted Discovery Runtime Integration.

Invariants:
- Reuses score_candidate_strategically() as deterministic baseline.
- Enforces evaluate_pre_dispatch_admission() + ProviderQuotaStore + pricing_config.py.
- Zero automatic provider fallback; never silently substitutes LOCAL when AI_ASSISTED/HYBRID is blocked.
- Never auto-excludes or auto-approves on missing evidence; preserves DNC/exclusion guards.
- Zero live calls during Dry Run / preflight estimation.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sales_engine.llm_gateway.interface import LLMRequest, LLMResponse
from sales_engine.llm_gateway.provider_governance import (
    ProviderAccountStore,
    ProviderQuotaStore,
    evaluate_pre_dispatch_admission,
)
from sales_engine.llm_gateway.six_provider_registry import (
    MODEL_CAPABILITY_CATALOG,
    SIX_PROVIDER_SPECS,
    build_six_provider_gateway,
    validate_provider_model_admission,
)
from sales_engine.research.pricing_config import get_strict_model_pricing
from sales_engine.discovery_v2.strategic_scorer import (
    StrategicEvidenceRecord,
    score_candidate_strategically,
)
from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile


VALID_ASSESSMENT_MODES = ("LOCAL", "AI_ASSISTED", "HYBRID")
HYBRID_DISCOVERY_MAX_OUTPUT_TOKENS = 600

HYBRID_DISCOVERY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "recommended_fit_band": {"type": "string"},
        "relationship_hypothesis": {"type": "string"},
        "discipline_summary": {"type": "string"},
        "confidence": {"type": "number"},
        "reasoning": {"type": "string"},
        "missing_evidence_note": {"type": "string"},
    },
    "required": [
        "recommended_fit_band",
        "relationship_hypothesis",
        "discipline_summary",
        "confidence",
        "reasoning",
        "missing_evidence_note",
    ],
    "additionalProperties": False,
}


def estimate_hybrid_discovery_preflight(
    *,
    provider_id: str,
    model_id: str,
    serialized_input_chars: int = 1200,
    max_output_tokens: int = HYBRID_DISCOVERY_MAX_OUTPUT_TOKENS,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Read-only admission and cost preflight for AI_ASSISTED / HYBRID Discovery.
    Zero network calls, zero DB writes.
    """
    pid = (provider_id or "gemini").strip().lower()
    mid = (model_id or "").strip()

    ok_reg, reg_err, _ = validate_provider_model_admission(pid, mid)
    pricing = get_strict_model_pricing(pid, mid)

    acct_store = ProviderAccountStore(db_path=db_path) if db_path else None
    quota_store = ProviderQuotaStore(db_path=db_path) if db_path else None
    acct_cfg = acct_store.get_effective_config(pid) if acct_store else None

    if acct_cfg is not None:
        adm = evaluate_pre_dispatch_admission(
            provider_id=pid,
            model_id=mid,
            account_cfg=acct_cfg,
            serialized_input_chars=serialized_input_chars,
            max_output_tokens=max_output_tokens,
            requires_json_schema=True,
            quota_store=quota_store,
        )
        admitted = bool(adm.get("admitted"))
        reasons = [adm["reason"]] if adm.get("reason") else []
        pspec = SIX_PROVIDER_SPECS.get(pid)
        if pspec and not (os.environ.get(pspec.env_var) or "").strip():
            admitted = False
            reasons.append(f"CREDENTIAL_MISSING: {pspec.env_var} is not set.")
        est_micro = adm.get("estimated_paid_equivalent_micro_usd") or adm.get("estimated_micro_usd")
    else:
        reasons = []
        if not ok_reg:
            reasons.append(reg_err)
        pspec = SIX_PROVIDER_SPECS.get(pid)
        if pspec and not (os.environ.get(pspec.env_var) or "").strip():
            reasons.append(f"CREDENTIAL_MISSING: {pspec.env_var} is not set.")
        if pricing is None or pricing.input_usd_per_1m is None or pricing.output_usd_per_1m is None:
            reasons.append("PRICING_UNKNOWN: Model pricing must be verified before live dispatch.")
            est_micro = None
        else:
            est_in_tok = max(1, serialized_input_chars // 4) + 200
            est_usd = (est_in_tok / 1_000_000.0) * pricing.input_usd_per_1m + (max_output_tokens / 1_000_000.0) * pricing.output_usd_per_1m
            est_micro = int(round(est_usd * 1_000_000))
        admitted = len(reasons) == 0

    return {
        "admitted": admitted,
        "blocking_reasons": reasons,
        "provider_id": pid,
        "model_id": mid,
        "estimated_max_micro_usd": est_micro,
        "estimated_max_usd": round(est_micro / 1_000_000.0, 6) if est_micro is not None else None,
        "pricing_version": pricing.pricing_version if pricing else "UNKNOWN",
    }


def assess_candidate_hybrid(
    *,
    assessment_mode: str,
    candidate_id: str,
    company_name: str,
    domain: str,
    observations: Sequence[Any],
    strategy: DiscoveryStrategyProfile,
    provider_id: str = "gemini",
    model_id: str = "gemini-3.5-flash-lite",
    db_path: Optional[str] = None,
    gateway_override: Optional[Any] = None,
    target_markets: Optional[Sequence[str]] = None,
    knowledge_context: Optional[Dict[str, Any]] = None,
    knowledge_session: Optional[Any] = None,
) -> Tuple[StrategicEvidenceRecord, Dict[str, Any]]:
    """
    Evaluate a discovered candidate in LOCAL, AI_ASSISTED, or HYBRID mode.
    Always computes deterministic score_candidate_strategically() first; never
    silently substitutes LOCAL when AI_ASSISTED/HYBRID is blocked.
    """
    eff_mode = (assessment_mode or "LOCAL").strip().upper()
    if eff_mode not in VALID_ASSESSMENT_MODES:
        raise ValueError(f"Invalid assessment_mode '{assessment_mode}'.")

    ev_record = score_candidate_strategically(
        candidate_id=candidate_id,
        company_name=company_name,
        domain=domain,
        observations=observations,
        strategy=strategy,
        target_markets=target_markets,
        knowledge_context=knowledge_context,
        knowledge_session=knowledge_session,
    )

    if eff_mode == "LOCAL":
        return ev_record, {
            "assessment_mode": "LOCAL",
            "ai_status": "NOT_REQUESTED",
            "local_score": ev_record.strategic_fit_score,
            "local_fit_band": ev_record.fit_band,
            "requires_operator_review": False,
        }

    # Build bounded prompt from observations
    obs_lines = []
    for o in list(observations)[:5]:
        obs_lines.append(
            f"- Title: {(getattr(o, 'title', '') or '')[:120]} | URL: {(getattr(o, 'url', '') or '')[:160]} | Snippet: {(getattr(o, 'snippet', '') or '')[:260]}"
        )
    obs_text = "\n".join(obs_lines) or "No search observations."
    prompt = (
        f"Company: {company_name} ({domain})\n"
        f"Local deterministic score: {ev_record.strategic_fit_score} ({ev_record.fit_band})\n"
        f"Observations:\n{obs_text}\n"
        "Assess strategic BIM/engineering fit strictly from observed text. "
        "Do not invent missing facts or auto-exclude on missing evidence."
    )[:4000]

    preflight = estimate_hybrid_discovery_preflight(
        provider_id=provider_id,
        model_id=model_id,
        serialized_input_chars=len(prompt),
        max_output_tokens=HYBRID_DISCOVERY_MAX_OUTPUT_TOKENS,
        db_path=db_path,
    )

    if not preflight["admitted"] and gateway_override is None:
        return ev_record, {
            "assessment_mode": eff_mode,
            "ai_status": "BLOCKED_ADMISSION",
            "blocking_reasons": preflight["blocking_reasons"],
            "provider_id": preflight["provider_id"],
            "model_id": preflight["model_id"],
            "local_score": ev_record.strategic_fit_score,
            "local_fit_band": ev_record.fit_band,
            "requires_operator_review": True,
        }

    gw = gateway_override or build_six_provider_gateway(
        provider_id=preflight["provider_id"],
        model=preflight["model_id"],
        requires_json_schema=True,
    )
    req = LLMRequest(
        task_id="discovery_hybrid_assessment",
        prompt=prompt,
        system_prompt=(
            "You are a B2B engineering discovery analyst for pyBIM. "
            "Return valid JSON only matching the schema. Never fabricate facts."
        ),
        provider=preflight["provider_id"],
        model=preflight["model_id"],
        response_schema=HYBRID_DISCOVERY_SCHEMA,
        temperature=0.0,
        max_output_tokens=HYBRID_DISCOVERY_MAX_OUTPUT_TOKENS,
        timeout_seconds=30.0,
    )

    try:
        resp: LLMResponse = gw.generate(req)
    except Exception as e:
        return ev_record, {
            "assessment_mode": eff_mode,
            "ai_status": "FAILED",
            "error": str(e),
            "provider_id": preflight["provider_id"],
            "model_id": preflight["model_id"],
            "local_score": ev_record.strategic_fit_score,
            "local_fit_band": ev_record.fit_band,
            "requires_operator_review": True,
        }

    parsed = getattr(resp, "parsed_json", None)
    if not parsed and getattr(resp, "content", None):
        try:
            parsed = json.loads(resp.content)
        except Exception:
            parsed = None

    if not isinstance(parsed, dict) or not getattr(resp, "ok", True):
        return ev_record, {
            "assessment_mode": eff_mode,
            "ai_status": "SCHEMA_INVALID",
            "provider_id": preflight["provider_id"],
            "model_id": preflight["model_id"],
            "local_score": ev_record.strategic_fit_score,
            "local_fit_band": ev_record.fit_band,
            "requires_operator_review": True,
        }

    return ev_record, {
        "assessment_mode": eff_mode,
        "ai_status": "SUCCESS",
        "provider_id": preflight["provider_id"],
        "model_id": preflight["model_id"],
        "local_score": ev_record.strategic_fit_score,
        "local_fit_band": ev_record.fit_band,
        "ai_assessment": {
            "recommended_fit_band": parsed.get("recommended_fit_band", "unknown"),
            "relationship_hypothesis": parsed.get("relationship_hypothesis", "unknown"),
            "discipline_summary": parsed.get("discipline_summary", ""),
            "confidence": parsed.get("confidence", 0.0),
            "reasoning": parsed.get("reasoning", ""),
            "missing_evidence_note": parsed.get("missing_evidence_note", ""),
        },
        "input_tokens": getattr(resp, "input_tokens", None),
        "output_tokens": getattr(resp, "output_tokens", None),
        "estimated_cost_usd": preflight["estimated_max_usd"],
        "pricing_version": preflight["pricing_version"],
        "requires_operator_review": True,
    }
