"""
sales_engine/research/company_analysis_service.py
Provider-agnostic LLM analysis service for Research Pipeline V2.1.
P0/P1 Hardening Features:
- Multi-pass bounded chunking processing ALL eligible stored snapshot pages with evidence-preserving aggregation.
- Explicit accounting: records analyzed_pages_count, chunks_count, omitted_pages_count, provider_calls_count, and omission reasons.
- Strict source evidence verification: checks source_url against specific cited page, verifies excerpt in cited page text,
  and quarantines ungrounded factual fields (grounded_in_snapshot=False, selectable_for_approval=False).
- Strict JSON schema validation for 13 pyBIM fields supporting "Not Found" states for all fields including priority.
- Integration with authoritative pricing config (pricing_config.py), server-side authorization enforcement,
  budget cap verification, and fail-closed security.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sales_engine.llm_gateway.config import GatewayConfig
from sales_engine.llm_gateway.contracts import LLMRequest, LLMResponse
from sales_engine.llm_gateway.errors import LLMNotConfiguredError, LLMAuthenticationError, LLMTimeoutError
from sales_engine.llm_gateway.interface import LLMProviderGateway
from sales_engine.llm_gateway.providers.openai_provider import OpenAIProvider, DEFAULT_ALLOWED_HOSTS
from sales_engine.llm_gateway.registry import ProviderRegistry
from sales_engine.research.research_store import (
    ResearchSnapshot,
    ResearchSnapshotStore,
    CompanyAnalysisRecord,
    AnalysisChunkRecord,
)
from sales_engine.research.page_classifier import PageCategory, PageClassification, classify_page
from sales_engine.research.pricing_config import (
    get_model_pricing,
    calculate_cost,
    verify_analysis_auth_token,
    DEFAULT_GEMINI_MODEL,
)
from sales_engine.research.research_budget import (
    calculate_cost_micro_usd,
    usd_to_micro_ceil,
    usd_to_micro_exact,
    usd_to_micro_floor,
    micro_to_usd,
)

logger = logging.getLogger(__name__)

GEMINI_INTER_CHUNK_DELAY_ENV_VAR = "SALESAI_GEMINI_INTER_CHUNK_DELAY_SECONDS"
DEFAULT_GEMINI_INTER_CHUNK_DELAY_SECONDS = 2.0
MAX_GEMINI_INTER_CHUNK_DELAY_SECONDS = 300.0


def resolve_gemini_inter_chunk_delay(inter_chunk_delay_seconds: Optional[float] = None) -> float:
    """
    Resolves and validates the Gemini inter-chunk pacing delay in seconds.
    Uses explicit parameter if provided, otherwise SALESAI_GEMINI_INTER_CHUNK_DELAY_SECONDS,
    defaulting to 2.0s. Allows 0 to disable pacing; rejects non-numeric, boolean,
    negative, non-finite, or excessive (>300s) values.
    """
    raw_val: Any = inter_chunk_delay_seconds
    if raw_val is None:
        env_raw = os.environ.get(GEMINI_INTER_CHUNK_DELAY_ENV_VAR)
        if env_raw is None or not str(env_raw).strip():
            return DEFAULT_GEMINI_INTER_CHUNK_DELAY_SECONDS
        raw_val = str(env_raw).strip()

    if isinstance(raw_val, bool):
        raise ValueError(f"Invalid {GEMINI_INTER_CHUNK_DELAY_ENV_VAR}: boolean values are not allowed.")
    try:
        delay = float(raw_val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {GEMINI_INTER_CHUNK_DELAY_ENV_VAR} '{raw_val}': must be a finite number.") from exc

    if not math.isfinite(delay) or delay < 0.0 or delay > MAX_GEMINI_INTER_CHUNK_DELAY_SECONDS:
        raise ValueError(
            f"Invalid {GEMINI_INTER_CHUNK_DELAY_ENV_VAR} '{raw_val}': "
            f"must be finite and between 0.0 and {MAX_GEMINI_INTER_CHUNK_DELAY_SECONDS} seconds."
        )
    return delay

# Canonical schema and prompt versions for chunk checkpoints
SCHEMA_VERSION = "2.1.0"
PROMPT_VERSION = "2.1.0"

# Canonical 13-field extraction schema for LLM structured output
LEAD_REGISTER_13_FIELDS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "company_name": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "legal_identity": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "geographic_location": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "telephone_numbers": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "business_activities": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "official_website": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "responsible_person": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "descriptions_and_notes": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "job_advertisement_links": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "other_links_and_references": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "contact_email_addresses": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "priority_level": {
            "type": "object",
            "properties": {
                "value": {"type": "string", "enum": ["A", "B", "C", "Not Found", "Unassigned"]},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
        "priority_rationale": {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "source_url": {"type": "string"},
                "evidence_excerpt": {"type": "string"},
                "confidence": {"type": "number"},
                "is_hypothesis": {"type": "boolean"},
            },
            "required": ["value", "source_url", "confidence", "is_hypothesis"],
            "additionalProperties": False,
        },
    },
    "required": [
        "company_name",
        "legal_identity",
        "geographic_location",
        "telephone_numbers",
        "business_activities",
        "official_website",
        "responsible_person",
        "descriptions_and_notes",
        "job_advertisement_links",
        "other_links_and_references",
        "contact_email_addresses",
        "priority_level",
        "priority_rationale",
    ],
    "additionalProperties": False,
}


def diagnose_gemini_credential_status() -> Dict[str, Any]:
    """
    Safely inspects DPAPI credential vault and environment status for Google Gemini.
    NEVER logs, prints, or returns API secret values.
    Returns:
        {
            "status": "CONFIGURED" | "NOT_LOADED_IN_PROCESS" | "MISSING_VAULT_KEY",
            "message": str,
            "vault_path_exists": bool,
            "env_loaded": bool
        }
    """
    secret_folder = os.path.expandvars(r"%APPDATA%\pyBIM\SalesAI\api-secrets")
    dpapi_file = os.path.join(secret_folder, "GEMINI_API_KEY.dpapi")
    vault_exists = os.path.exists(dpapi_file)
    env_loaded = bool(os.environ.get("GEMINI_API_KEY", "").strip())

    if env_loaded:
        return {
            "status": "CONFIGURED",
            "message": "Gemini API credential is loaded into the current process environment.",
            "vault_path_exists": vault_exists,
            "env_loaded": True,
        }
    elif vault_exists:
        return {
            "status": "NOT_LOADED_IN_PROCESS",
            "message": "Gemini key is saved in DPAPI vault but not loaded into the active process. Run scripts/SALESAI-SEVEN-PROVIDERS.ps1 -Mode LoadAll or restart launcher.",
            "vault_path_exists": True,
            "env_loaded": False,
        }
    else:
        return {
            "status": "MISSING_VAULT_KEY",
            "message": "No DPAPI encrypted credential found in vault. Run scripts/SALESAI-SEVEN-PROVIDERS.ps1 -Mode SetupOne -Provider Gemini to securely configure.",
            "vault_path_exists": False,
            "env_loaded": False,
        }


def build_analysis_gateway(
    provider_id: str = "gemini",
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    client: Optional[Any] = None,
    transport: Optional[Any] = None,
    allow_mock_unverified: Optional[bool] = None,
) -> Tuple[LLMProviderGateway, str]:
    """
    PHASE-02M-02: Builds the unified LLMProviderGateway via six_provider_registry
    for any of the six registered providers (Gemini, Groq, OpenAI, OpenRouter,
    Cohere v2 native, NVIDIA NIM). Fail-closed on unknown models, missing pricing,
    unverified entitlements, or commercial-use blockers.
    Returns (gateway, effective_model).
    """
    from sales_engine.llm_gateway.six_provider_registry import build_six_provider_gateway

    gw, target_model, _ = build_six_provider_gateway(
        provider_id=provider_id,
        model=model,
        api_key=api_key,
        client=client,
        transport=transport,
        requires_json_schema=True,
        allow_mock_unverified=allow_mock_unverified,
    )
    return gw, target_model


def select_pages_for_analysis(
    snapshot: ResearchSnapshot,
    max_projects: int = 3,
    max_total_chars: int = 160_000,
    max_total_pages: int = 20,
    knowledge_session: Optional[Any] = None,
    approved_fields: Optional[Dict[str, Any]] = None,
    overrides: Optional[Any] = None,
) -> Tuple[List[Any], Dict[str, str], Dict[str, Any]]:
    """
    PHASE-02C-01: Evidence-Aware Intelligent AI Page Selection Algorithm.
    Delegates to run_intelligent_page_selection() for multi-label IT/EN/DE/FR/NL
    classification, safe exact & near-duplicate detection with unique-fact
    preservation, 13-field evidence coverage, and minimum-sufficient selection.
    Preserves all 02B-01 extraction quality gates and Commit 69 cost parity.
    """
    from sales_engine.research.intelligent_page_selector import run_intelligent_page_selection

    return run_intelligent_page_selection(
        snapshot,
        max_total_chars=max_total_chars,
        max_total_pages=max_total_pages,
        knowledge_session=knowledge_session,
        approved_fields=approved_fields,
        overrides=overrides,
    )


def partition_snapshot_into_chunks(
    snapshot: ResearchSnapshot,
    chunk_size_chars: int = 40_000,
    use_page_selection: bool = True,
    knowledge_session: Optional[Any] = None,
    approved_fields: Optional[Dict[str, Any]] = None,
    overrides: Optional[Any] = None,
    preselected_pages: Optional[List[Any]] = None,
    preselected_omitted: Optional[Dict[str, str]] = None,
) -> Tuple[List[Dict[str, Any]], List[Any], Dict[str, str]]:
    """
    Partitions pages of a snapshot into bounded chunks.
    When use_page_selection=True (default), applies the Evidence-Aware Intelligent AI Page Selection
    Algorithm to filter noise, deduplicate redundant pages, maximize 13-field evidence coverage,
    and guarantee exact preview/execution parity under equivalent frozen inputs.
    Returns:
      (chunks, eligible_pages, omitted_pages_reasons)
    """
    if preselected_pages is not None:
        eligible_pages = list(preselected_pages)
        omitted_pages_reasons = dict(preselected_omitted or {})
    elif use_page_selection:
        eligible_pages, omitted_pages_reasons, _ = select_pages_for_analysis(
            snapshot,
            knowledge_session=knowledge_session,
            approved_fields=approved_fields,
            overrides=overrides,
        )
    else:
        from sales_engine.research.content_extraction import assess_page_evidence_quality

        eligible_pages: List[Any] = []
        omitted_pages_reasons: Dict[str, str] = {}
        seen_content_hashes: Set[str] = set()

        for p in snapshot.pages:
            target_url = p.requested_url or p.resolved_url
            if p.retrieval_status != "FETCH_SUCCESS":
                omitted_pages_reasons[target_url] = f"Retrieval status was {p.retrieval_status}"
                continue
            q = assess_page_evidence_quality(p)
            if not q.get("is_ai_eligible"):
                reason_detail = (q.get("decision_reasons") or ["Insufficient usable body content"])[0]
                omitted_pages_reasons[target_url] = f"Extraction quality {q['quality_status']}: {reason_detail}"
                continue
            body = (p.cleaned_text or "").strip()
            if not body:
                omitted_pages_reasons[target_url] = "Extraction quality EMPTY_BODY: Page cleaned text content is empty"
                continue

            c_hash = (
                q.get("body_content_sha256")
                or getattr(p, "body_content_sha256", None)
                or p.content_sha256
                or hashlib.sha256(body.encode("utf-8")).hexdigest()
            )
            if c_hash in seen_content_hashes:
                omitted_pages_reasons[target_url] = "Exact duplicate page content"
                continue
            seen_content_hashes.add(c_hash)
            eligible_pages.append(p)

        # Sort pages by priority order: Homepage, Contacts, About, Services, BIM, Legal, etc.
        priority_order = ["home", "contacts", "about", "services", "bim", "legal", "projects", "careers", "general"]
        def get_sort_key(p: Any) -> int:
            pt = (p.page_type or "general").lower()
            return priority_order.index(pt) if pt in priority_order else 99

        eligible_pages.sort(key=get_sort_key)

    chunks: List[Dict[str, Any]] = []
    current_chunk_blocks: List[str] = []
    current_chunk_urls: List[str] = []
    current_chunk_ev_ids: List[str] = []
    current_chunk_chars = 0

    # Deduplicate identical body content in prompt payload while preserving ALL selected source URLs
    deduped_entries: List[Dict[str, Any]] = []
    by_body_hash: Dict[str, Dict[str, Any]] = {}
    for p in eligible_pages:
        raw_text = (p.cleaned_text or "").strip()
        if not raw_text:
            continue
        bhash = (
            getattr(p, "body_content_sha256", None)
            or getattr(p, "content_sha256", None)
            or hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        )
        p_url = p.resolved_url or p.requested_url
        p_ev = getattr(p, "evidence_id", None)
        if bhash in by_body_hash:
            if p_url and p_url not in by_body_hash[bhash]["urls"]:
                by_body_hash[bhash]["urls"].append(p_url)
            if p_ev and p_ev not in by_body_hash[bhash]["evidence_ids"]:
                by_body_hash[bhash]["evidence_ids"].append(p_ev)
            continue
        ent = {
            "page": p,
            "raw_text": raw_text,
            "urls": [p_url] if p_url else [],
            "evidence_ids": [p_ev] if p_ev else [],
        }
        by_body_hash[bhash] = ent
        deduped_entries.append(ent)

    for idx, ent in enumerate(deduped_entries, 1):
        p = ent["page"]
        raw_text = ent["raw_text"]
        alias_line = (f"Alias URLs: {', '.join(ent['urls'][1:])}\n" if len(ent["urls"]) > 1 else "")
        # Oversized page handling: if page text alone exceeds chunk_size_chars,
        # split it into sub-parts preserving URL and section metadata
        page_blocks: List[str] = []
        if len(raw_text) > chunk_size_chars:
            part_size = max(10_000, chunk_size_chars - 2_000)
            parts = [raw_text[i:i + part_size] for i in range(0, len(raw_text), part_size)]
            for sub_idx, sub_text in enumerate(parts, 1):
                page_blocks.append(
                    f"=== DOCUMENT #{idx} (Part {sub_idx}/{len(parts)}) ===\n"
                    f"URL: {p.resolved_url}\n"
                    f"{alias_line}"
                    f"Section: {p.page_type}\n"
                    f"Title: {p.title or 'N/A'}\n"
                    f"Content:\n{sub_text.strip()}\n"
                )
        else:
            page_blocks.append(
                f"=== DOCUMENT #{idx} ===\n"
                f"URL: {p.resolved_url}\n"
                f"{alias_line}"
                f"Section: {p.page_type}\n"
                f"Title: {p.title or 'N/A'}\n"
                f"Content:\n{raw_text}\n"
            )

        for block in page_blocks:
            block_len = len(block)
            if current_chunk_blocks and (current_chunk_chars + block_len > chunk_size_chars):
                chunks.append({
                    "chunk_index": len(chunks) + 1,
                    "text": "\n".join(current_chunk_blocks),
                    "urls": list(current_chunk_urls),
                    "evidence_ids": list(current_chunk_ev_ids),
                })
                current_chunk_blocks = [block]
                current_chunk_urls = list(ent["urls"])
                current_chunk_ev_ids = list(ent["evidence_ids"])
                current_chunk_chars = block_len
            else:
                current_chunk_blocks.append(block)
                for u_item in ent["urls"]:
                    if u_item not in current_chunk_urls:
                        current_chunk_urls.append(u_item)
                for ev_item in ent["evidence_ids"]:
                    if ev_item not in current_chunk_ev_ids:
                        current_chunk_ev_ids.append(ev_item)
                current_chunk_chars += block_len

    if current_chunk_blocks:
        chunks.append({
            "chunk_index": len(chunks) + 1,
            "text": "\n".join(current_chunk_blocks),
            "urls": list(current_chunk_urls),
            "evidence_ids": list(current_chunk_ev_ids),
        })

    return chunks, eligible_pages, omitted_pages_reasons


def prepare_token_aware_context(snapshot: ResearchSnapshot, max_chars: int = 40_000) -> str:
    """
    Backwards-compatible single-pass context preparation.
    Uses partition_snapshot_into_chunks under the hood.
    """
    chunks, _, _ = partition_snapshot_into_chunks(snapshot, chunk_size_chars=max_chars)
    if not chunks:
        return ""
    return chunks[0]["text"]


def merge_field_proposals(
    current_best: Dict[str, Any],
    new_proposals: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Merges factual field proposals from multiple chunk analysis passes.
    Prefers grounded observed facts over 'Not Found' and analytical hypotheses.
    """
    merged = dict(current_best)

    for field_name, new_f in new_proposals.items():
        if not isinstance(new_f, dict):
            continue
        new_val = str(new_f.get("value", "")).strip()
        new_conf = float(new_f.get("confidence", 0.0) or 0.0)
        new_hyp = bool(new_f.get("is_hypothesis", False))

        if field_name not in merged:
            merged[field_name] = new_f
            continue

        curr_f = merged[field_name]
        curr_val = str(curr_f.get("value", "")).strip()
        curr_conf = float(curr_f.get("confidence", 0.0) or 0.0)
        curr_hyp = bool(curr_f.get("is_hypothesis", False))

        # Promotion logic:
        # 1. If current is 'Not Found' or empty, and new is found -> promote new
        if curr_val in ("Not Found", "", "None") and new_val not in ("Not Found", "", "None"):
            merged[field_name] = new_f
        # 2. If current is hypothesis but new is observed fact -> promote new
        elif curr_hyp and not new_hyp and new_val not in ("Not Found", "", "None"):
            merged[field_name] = new_f
        # 3. If both are facts/hypotheses, prefer higher confidence
        elif new_conf > curr_conf and new_val not in ("Not Found", "", "None"):
            merged[field_name] = new_f

    return merged


def validate_chunk_checkpoint_integrity(
    cp: AnalysisChunkRecord,
    expected_chunk_hash: str,
    snapshot_checksum: str,
    expected_provider: str,
    expected_model: str,
    expected_schema_version: str = "2.1.0",
    expected_prompt_version: str = "2.1.0",
) -> Tuple[bool, Optional[str]]:
    """
    P0-2: Strict revalidation of existing or legacy chunk checkpoints before reuse.
    Verifies:
      - Full identity contract (candidate, snapshot, checksum, hash, provider, model, schema/prompt versions)
      - Checkpoint status == 'COMPLETED'
      - Valid non-empty JSON proposals conforming to the 13 required fields
      - Nested field structure (value, source_url, confidence, is_hypothesis)
      - Finish reason is not truncated (e.g. length, max_tokens)
    Returns (is_valid, rejection_reason).
    """
    if cp.status != "COMPLETED":
        return False, f"Status is not COMPLETED ({cp.status})"
    if cp.chunk_hash != expected_chunk_hash:
        return False, f"Chunk content hash mismatch (cp: {cp.chunk_hash[:8]} vs planned: {expected_chunk_hash[:8]})"
    if cp.snapshot_checksum != snapshot_checksum:
        return False, "Snapshot content checksum mismatch"
    if cp.provider != expected_provider:
        return False, f"Provider mismatch ({cp.provider} vs {expected_provider})"
    if cp.model != expected_model:
        return False, f"Model mismatch ({cp.model} vs {expected_model})"
    if cp.schema_version != expected_schema_version or cp.prompt_version != expected_prompt_version:
        return False, f"Extraction contract version mismatch (schema {cp.schema_version}, prompt {cp.prompt_version})"

    # Check raw_response finish metadata if available in error_message or raw text
    err_lower = (cp.error_message or "").lower()
    if "truncated" in err_lower or "finish_reason: length" in err_lower or "finish_reason: max_tokens" in err_lower:
        return False, "Checkpoint output was truncated by provider"

    # Validate proposed fields JSON
    pf = cp.proposed_fields
    if not isinstance(pf, dict) or not pf:
        return False, "Checkpoint proposed_fields is empty or malformed"

    required_13 = list(LEAD_REGISTER_13_FIELDS_SCHEMA["properties"].keys())
    missing_fields = [
        f for f in required_13
        if f not in pf
        or not isinstance(pf[f], dict)
        or not all(k in pf[f] for k in ("value", "source_url", "confidence", "is_hypothesis"))
    ]
    if missing_fields:
        return False, f"Checkpoint proposed_fields missing or malformed required fields: {missing_fields}"

    return True, None


def verify_field_evidence_excerpts(
    snapshot: ResearchSnapshot,
    proposed_fields: Dict[str, Any],
) -> Dict[str, Any]:
    """
    P0-C: Strict Source Evidence Grounding.
    - Validates each factual proposal against the specific cited source_url.
    - Verifies evidence_excerpt is present as a substring within that specific page.
    - If cited URL is not in snapshot or excerpt is missing/fabricated, rejects or quarantines
      the proposal (grounded_in_snapshot=False, selectable_for_approval=False, quarantined=True).
    - Preserves ungrounded proposals only as labeled unverified AI outputs.
    """
    snapshot_pages = {
        p.resolved_url: " ".join(
            part for part in (p.title or "", p.meta_description or "", p.cleaned_text or "") if part
        ).lower()
        for p in snapshot.pages
        if p.retrieval_status == "FETCH_SUCCESS"
    }
    canon_dom = (getattr(snapshot, "canonical_domain", None) or "").strip().lower().removeprefix("www.")

    verified_fields = {}
    for key, field_obj in proposed_fields.items():
        if not isinstance(field_obj, dict):
            verified_fields[key] = field_obj
            continue

        f_copy = dict(field_obj)
        val = str(f_copy.get("value", "")).strip()
        s_url = str(f_copy.get("source_url", "")).strip()
        excerpt = str(f_copy.get("evidence_excerpt", "")).strip()
        is_hyp = bool(f_copy.get("is_hypothesis", False))

        # Unknown / Not Found is valid and inherently grounded
        if val in ("Not Found", "", "None", "Unassigned"):
            f_copy["grounded_in_snapshot"] = True
            f_copy["excerpt_verified"] = True
            f_copy["selectable_for_approval"] = True
            f_copy["quarantined"] = False
        elif is_hyp and key in ("priority_level", "priority_rationale"):
            # Analytical hypothesis does not require literal substring match on website
            f_copy["grounded_in_snapshot"] = True
            f_copy["excerpt_verified"] = True
            f_copy["selectable_for_approval"] = True
            f_copy["quarantined"] = False
        else:
            # Must match specific cited source_url
            page_text = None
            if s_url in snapshot_pages:
                page_text = snapshot_pages[s_url]
            else:
                # Try normalized match with/without trailing slash
                for snap_u, text in snapshot_pages.items():
                    if s_url.rstrip("/") == snap_u.rstrip("/"):
                        page_text = text
                        break

            if page_text is None:
                # Source URL not in snapshot!
                f_copy["grounded_in_snapshot"] = False
                f_copy["excerpt_verified"] = False
                f_copy["selectable_for_approval"] = False
                f_copy["quarantined"] = True
                f_copy["quarantine_reason"] = f"Cited source_url '{s_url}' was not fetched in this snapshot."
            else:
                f_copy["grounded_in_snapshot"] = True
                if excerpt:
                    excerpt_clean = " ".join(excerpt.lower().split())
                    text_clean = " ".join(page_text.split())
                    is_match = excerpt_clean in text_clean
                    # STAB-05C-FIN 13B: Official website URL/host citation grounded in cited snapshot URL/domain
                    if not is_match and key == "official_website":
                        ex_host = excerpt_clean.replace("https://", "").replace("http://", "").split("/")[0].removeprefix("www.")
                        su_host = s_url.lower().replace("https://", "").replace("http://", "").split("/")[0].removeprefix("www.")
                        if ex_host and (ex_host == su_host or (canon_dom and ex_host == canon_dom)):
                            is_match = True
                    # STAB-05C-FIN 13B: Ellipsis-joined multi-sentence excerpts ('...' / '…') — every non-trivial segment must appear verbatim
                    if not is_match and ("..." in excerpt_clean or "…" in excerpt_clean):
                        segs = [
                            s.strip()
                            for s in re.split(r"(?:\.\.\.|…)+", excerpt_clean)
                            if len(s.strip()) >= 18
                        ]
                        if segs and all(seg in text_clean for seg in segs):
                            is_match = True
                    if is_match:
                        f_copy["excerpt_verified"] = True
                        f_copy["selectable_for_approval"] = True
                        f_copy["quarantined"] = False
                    else:
                        f_copy["excerpt_verified"] = False
                        f_copy["selectable_for_approval"] = False
                        f_copy["quarantined"] = True
                        f_copy["quarantine_reason"] = "Evidence excerpt not found in cited page body."
                else:
                    # Missing evidence excerpt for factual claim
                    f_copy["excerpt_verified"] = False
                    f_copy["selectable_for_approval"] = False
                    f_copy["quarantined"] = True
                    f_copy["quarantine_reason"] = "Factual claim missing verbatim evidence excerpt."

        verified_fields[key] = f_copy

    return verified_fields


_ANALYSIS_LOCKS_GUARD = threading.Lock()
_ANALYSIS_LOCKS: Dict[Tuple[str, str, str, str], threading.Lock] = {}


def _get_analysis_lock(candidate_id: str, snapshot_id: str, provider: str, model: str) -> threading.Lock:
    """Return a per-(candidate, snapshot, provider, model) lock to serialize concurrent Resume runs."""
    key = (candidate_id, snapshot_id, provider, model)
    with _ANALYSIS_LOCKS_GUARD:
        lock = _ANALYSIS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _ANALYSIS_LOCKS[key] = lock
        return lock


def _resolve_global_budget_ledger(global_budget_ledger: Optional[Any] = None) -> Optional[Any]:
    """
    Resolve an active global BudgetLedger when explicitly supplied or enabled via
    SALESAI_BUDGET_ENABLED=true. Returns None when global budget ledger is not enabled.
    """
    if global_budget_ledger is not None:
        return global_budget_ledger
    raw_enabled = os.environ.get("SALESAI_BUDGET_ENABLED", "").strip().lower()
    if raw_enabled not in ("1", "true", "yes"):
        return None
    from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
    db_override = os.environ.get("SALESAI_LLM_USAGE_DB") or None
    return BudgetLedger(db_path=db_override, config=BudgetPolicyConfig.from_env())


def _build_research_model_candidate(provider_id: str, model: str) -> Any:
    """Build an authoritative ModelCandidate for global BudgetLedger per-attempt accounting."""
    from sales_engine.llm_gateway.contracts import ModelTier
    from sales_engine.llm_gateway.model_catalog import ModelCandidate, PricingMetadata

    pricing = get_model_pricing(provider_id, model)
    return ModelCandidate(
        candidate_id=f"research_{provider_id}_{model}"[:64],
        provider_id=provider_id,
        exact_model_id=model,
        tier=ModelTier.TIER_2_BALANCED,
        priority=1,
        enabled=True,
        allowed_tasks=["website_extraction"],
        verified_capabilities={"structured_json": True},
        pricing=PricingMetadata(
            currency="USD",
            input_per_1m=pricing.input_usd_per_1m,
            output_per_1m=pricing.output_usd_per_1m,
            effective_date=pricing.source_date,
        ),
    )


def execute_company_analysis(
    snapshot: ResearchSnapshot,
    candidate_id: str,
    provider_id: str = "gemini",
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    snapshot_store: Optional[ResearchSnapshotStore] = None,
    gateway_override: Optional[LLMProviderGateway] = None,
    auth_token: Optional[str] = None,
    require_auth: bool = False,
    max_approved_budget_usd: Optional[float] = None,
    chunk_size_chars: int = 40_000,
    inter_chunk_delay_seconds: Optional[float] = None,
    allow_replay_uncertain: bool = False,
    operator_id: str = "operator",
    uncertain_replay_approval: Optional[Dict[str, str]] = None,
    global_budget_ledger: Optional[Any] = None,
    knowledge_session: Optional[Any] = None,
    selection_overrides: Optional[Any] = None,
    expected_selection_fingerprint: Optional[str] = None,
    transport: Optional[str] = None,
    research_mode: Optional[str] = None,
    selected_fields: Optional[List[str]] = None,
    stage: str = "INITIAL",
    target_fields: Optional[List[str]] = None,
    approved_fields: Optional[Dict[str, Any]] = None,
    reg_record: Optional[Any] = None,
    field_reviews: Optional[Dict[str, Any]] = None,
    claims_to_verify: Optional[Dict[str, str]] = None,
) -> CompanyAnalysisRecord:
    """
    Analyzes an existing immutable ResearchSnapshot using the LLM Gateway.
    P0/P1 Features:
    - Bounded multi-pass chunking across ALL eligible pages.
    - Server-side authorization check (if require_auth=True).
    - Source evidence verification and field quarantining.
    - Full accounting of pages, chunks, provider calls, tokens, and costs.
    """
    effective_inter_chunk_delay = resolve_gemini_inter_chunk_delay(inter_chunk_delay_seconds)
    store = snapshot_store or ResearchSnapshotStore()
    now_iso = datetime.now(timezone.utc).isoformat()
    analysis_id = f"an_{uuid.uuid4().hex[:12]}"
    pid = provider_id.lower()
    effective_model = model or (DEFAULT_GEMINI_MODEL if pid == "gemini" else "default")

    # 0A. Validate Research Mode (never silently substitute modes)
    from sales_engine.research.multi_provider_research import (
        VALID_RESEARCH_MODES,
        build_mode_task_instructions,
        evaluate_cross_verification_outcome,
        validate_selected_fields,
    )

    if research_mode is not None:
        rmode = research_mode.strip().upper()
        if rmode not in VALID_RESEARCH_MODES:
            rec = CompanyAnalysisRecord(
                analysis_id=analysis_id,
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                provider=pid,
                model=effective_model,
                created_at=now_iso,
                status="FAILED",
                proposed_fields={},
                diagnostic_info=f"Invalid research mode '{research_mode}'.",
            )
            store.save_analysis_record(rec)
            return rec
        if rmode == "SELECTED_FIELDS":
            ok_sf, clean_sf, err_sf = validate_selected_fields(target_fields or selected_fields)
            if not ok_sf:
                rec = CompanyAnalysisRecord(
                    analysis_id=analysis_id,
                    candidate_id=candidate_id,
                    snapshot_id=snapshot.snapshot_id,
                    provider=pid,
                    model=effective_model,
                    created_at=now_iso,
                    status="FAILED",
                    proposed_fields={},
                    diagnostic_info=err_sf or "Invalid selected fields.",
                )
                store.save_analysis_record(rec)
                return rec

    # Optional frozen knowledge context binding (PHASE-02K-04; zero prompt/payload mutation)
    kb_prov_tag = ""
    if knowledge_session is not None and hasattr(knowledge_session, "get_research_context"):
        kb_rctx = knowledge_session.get_research_context(max_services=10)
        kb_prov = kb_rctx.provenance
        kb_prov_tag = (
            f" KnowledgeRef: snapshot={kb_prov.snapshot_id}, rev={kb_prov.approval_revision}, "
            f"freshness={kb_prov.freshness_status}, services={len(kb_rctx.bounded_relevant_services)}/{kb_rctx.total_catalog_services}."
        )

    # 0. Validate Candidate and Snapshot Ownership (Fail-closed)
    if snapshot.candidate_id != candidate_id:
        rec = CompanyAnalysisRecord(
            analysis_id=analysis_id,
            candidate_id=candidate_id,
            snapshot_id=snapshot.snapshot_id,
            provider=pid,
            model=effective_model,
            created_at=now_iso,
            status="SECURITY_VIOLATION",
            proposed_fields={},
            diagnostic_info=f"Cross-candidate snapshot reference prohibited. Snapshot belongs to '{snapshot.candidate_id}', not '{candidate_id}'.",
        )
        store.save_analysis_record(rec)
        return rec

    # 1. Validate Snapshot Content
    if not snapshot.pages or snapshot.pages_succeeded == 0:
        rec = CompanyAnalysisRecord(
            analysis_id=analysis_id,
            candidate_id=candidate_id,
            snapshot_id=snapshot.snapshot_id,
            provider=pid,
            model=effective_model,
            created_at=now_iso,
            status="FAILED",
            proposed_fields={},
            diagnostic_info="Snapshot contains 0 successful pages. Cannot analyze empty content.",
        )
        store.save_analysis_record(rec)
        return rec

    # 1B. Content Extraction Quality, Saved Selection & Pre-Dispatch Fingerprint Gate (PHASE-02B-01 / 02C-02)
    # Fail closed BEFORE creating/consuming budget cycles, auth nonces, reservations,
    # or dispatching provider calls when selection is stale, invalid, or yields 0 usable pages.
    effective_overrides = selection_overrides
    if effective_overrides is None and hasattr(store, "get_active_page_selection"):
        saved_sel = store.get_active_page_selection(
            candidate_id,
            snapshot.snapshot_id,
            expected_snapshot_checksum=snapshot.content_checksum,
        )
        if saved_sel:
            if saved_sel.get("is_stale"):
                rec = CompanyAnalysisRecord(
                    analysis_id=analysis_id,
                    candidate_id=candidate_id,
                    snapshot_id=snapshot.snapshot_id,
                    provider=pid,
                    model=effective_model,
                    created_at=now_iso,
                    status="FAILED",
                    proposed_fields={},
                    diagnostic_info="Saved page selection is stale (snapshot checksum changed). Review and re-save selection before analyzing.",
                )
                store.save_analysis_record(rec)
                return rec
            if saved_sel.get("needs_review"):
                rev_rsns = "; ".join(saved_sel.get("review_reasons") or ["Selected evidence changed during continuation."])
                rec = CompanyAnalysisRecord(
                    analysis_id=analysis_id,
                    candidate_id=candidate_id,
                    snapshot_id=snapshot.snapshot_id,
                    provider=pid,
                    model=effective_model,
                    created_at=now_iso,
                    status="FAILED",
                    proposed_fields={},
                    diagnostic_info=(
                        f"Saved manual selection requires explicit operator review before dispatch: {rev_rsns}. "
                        "Review and re-save selection. Zero budget reservations or provider calls were made."
                    ),
                )
                store.save_analysis_record(rec)
                return rec
            if saved_sel.get("selection_mode") == "MANUAL_OVERRIDE":
                from sales_engine.research.intelligent_page_selector import SelectionOverrideContract
                effective_overrides = SelectionOverrideContract(
                    selected_evidence_ids=list(saved_sel.get("selected_evidence_ids") or []),
                    selection_mode="MANUAL_OVERRIDE",
                    override_actor=saved_sel.get("operator_id"),
                )

    pre_sel_pages, pre_sel_omitted, sel_meta = select_pages_for_analysis(
        snapshot,
        knowledge_session=knowledge_session,
        overrides=effective_overrides,
    )
    if not sel_meta.get("is_valid_selection", True):
        err_txt = "; ".join(sel_meta.get("validation_errors") or ["Invalid page selection."])
        rec = CompanyAnalysisRecord(
            analysis_id=analysis_id,
            candidate_id=candidate_id,
            snapshot_id=snapshot.snapshot_id,
            provider=pid,
            model=effective_model,
            created_at=now_iso,
            status="FAILED",
            proposed_fields={},
            diagnostic_info=f"Operator page selection validation failed: {err_txt}. Zero budget reservations or provider calls were made.",
        )
        store.save_analysis_record(rec)
        return rec

    if expected_selection_fingerprint and sel_meta.get("selection_plan_fingerprint") != expected_selection_fingerprint:
        rec = CompanyAnalysisRecord(
            analysis_id=analysis_id,
            candidate_id=candidate_id,
            snapshot_id=snapshot.snapshot_id,
            provider=pid,
            model=effective_model,
            created_at=now_iso,
            status="FAILED",
            proposed_fields={},
            diagnostic_info=(
                "Selection plan fingerprint mismatch (stale or tampered selection). "
                "Refresh Research Review preview before dispatching analysis. Zero budget reservations or provider calls were made."
            ),
        )
        store.save_analysis_record(rec)
        return rec

    # 1B-2. Incremental Plan Stage Limits (20 INITIAL + 20 SUPPLEMENTARY, max 40 distinct pages)
    from sales_engine.research.incremental_research import (
        INCREMENTAL_MAX_TOTAL_PAGES,
        INCREMENTAL_PLAN_VERSION,
        INITIAL_MAX_PAGES,
        SUPPLEMENTARY_MAX_PAGES,
        compute_actual_field_coverage,
        compute_request_fingerprint,
        evaluate_stopping_rule,
        plan_provider_aware_chunks,
    )
    from sales_engine.research.intelligent_page_selector import RESEARCH_13_FIELDS

    eff_stage = (stage or "INITIAL").strip().upper()
    if eff_stage not in ("INITIAL", "SUPPLEMENTARY"):
        eff_stage = "INITIAL"
    prior_plan = store.get_active_research_plan(candidate_id, snapshot.snapshot_id) if hasattr(store, "get_active_research_plan") else None
    if hasattr(store, "resolve_verified_analyzed_evidence"):
        _verified_prior = store.resolve_verified_analyzed_evidence(
            candidate_id,
            snapshot.snapshot_id,
            snapshot_pages=snapshot.pages,
        )
        prior_analyzed_ids = list(_verified_prior.get("verified_evidence_ids") or [])
    else:
        prior_analyzed_ids = list((prior_plan or {}).get("analyzed_evidence_ids") or [])

    if eff_stage == "INITIAL" and len(pre_sel_pages) > INITIAL_MAX_PAGES:
        rec = CompanyAnalysisRecord(
            analysis_id=analysis_id,
            candidate_id=candidate_id,
            snapshot_id=snapshot.snapshot_id,
            provider=pid,
            model=effective_model,
            created_at=now_iso,
            status="FAILED",
            proposed_fields={},
            diagnostic_info=(
                f"Initial selection ({len(pre_sel_pages)} pages) exceeds maximum initial limit of "
                f"{INITIAL_MAX_PAGES} pages. Reduce selection and re-save before dispatching."
            ),
        )
        store.save_analysis_record(rec)
        return rec
    elif eff_stage == "SUPPLEMENTARY":
        if len(pre_sel_pages) > SUPPLEMENTARY_MAX_PAGES:
            rec = CompanyAnalysisRecord(
                analysis_id=analysis_id,
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                provider=pid,
                model=effective_model,
                created_at=now_iso,
                status="FAILED",
                proposed_fields={},
                diagnostic_info=(
                    f"Supplementary selection ({len(pre_sel_pages)} pages) exceeds maximum supplementary limit of "
                    f"{SUPPLEMENTARY_MAX_PAGES} pages."
                ),
            )
            store.save_analysis_record(rec)
            return rec
        combined_ids = set(prior_analyzed_ids) | {
            str(getattr(p, "evidence_id", "")) for p in pre_sel_pages if getattr(p, "evidence_id", None)
        }
        if len(combined_ids) > INCREMENTAL_MAX_TOTAL_PAGES:
            rec = CompanyAnalysisRecord(
                analysis_id=analysis_id,
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                provider=pid,
                model=effective_model,
                created_at=now_iso,
                status="FAILED",
                proposed_fields={},
                diagnostic_info=(
                    f"Incremental plan ceiling exceeded: {len(combined_ids)} distinct pages > "
                    f"{INCREMENTAL_MAX_TOTAL_PAGES} maximum."
                ),
            )
            store.save_analysis_record(rec)
            return rec

    eff_rmode = (research_mode or "FULL_RESEARCH").strip().upper()
    eff_target_fields = list(target_fields or selected_fields or [])
    if eff_rmode == "MISSING_FIELDS":
        cov_pre = compute_actual_field_coverage(
            reg_record=reg_record,
            field_reviews=field_reviews,
            selection_meta=sel_meta,
        )
        if not eff_target_fields:
            eff_target_fields = list(cov_pre["missing_or_weak_fields"])
        should_stop_pre, stop_reason_pre = evaluate_stopping_rule(
            research_mode=eff_rmode,
            coverage_summary=cov_pre,
            target_fields=eff_target_fields,
        )
        if should_stop_pre:
            rec = CompanyAnalysisRecord(
                analysis_id=analysis_id,
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                provider=pid,
                model=effective_model,
                created_at=now_iso,
                status="SUCCESS",
                proposed_fields={},
                diagnostic_info=f"Stopped early without paid dispatch: {stop_reason_pre}",
                analyzed_pages_count=0,
                chunks_count=0,
                omitted_pages_count=len(pre_sel_omitted),
                omitted_pages_reasons=pre_sel_omitted,
            )
            store.save_analysis_record(rec)
            return rec
    if not eff_target_fields:
        eff_target_fields = list(RESEARCH_13_FIELDS)

    chunks, eligible_pages, omitted_reasons = partition_snapshot_into_chunks(
        snapshot,
        chunk_size_chars=chunk_size_chars,
        knowledge_session=knowledge_session,
        overrides=effective_overrides,
        preselected_pages=pre_sel_pages,
        preselected_omitted=pre_sel_omitted,
    )
    if not chunks:
        eq_sum = sel_meta.get("extraction_quality_summary", {})
        rec = CompanyAnalysisRecord(
            analysis_id=analysis_id,
            candidate_id=candidate_id,
            snapshot_id=snapshot.snapshot_id,
            provider=pid,
            model=effective_model,
            created_at=now_iso,
            status="FAILED",
            proposed_fields={},
            diagnostic_info=(
                f"Insufficient usable content for AI analysis: "
                f"retrieved={eq_sum.get('pages_retrieved', 0)}, "
                f"usable={eq_sum.get('usable_content_pages', 0)}, "
                f"selected={sel_meta.get('selected_pages_count', 0)}, "
                f"title_only_or_failed={eq_sum.get('title_only_or_failed_pages', 0)}, "
                f"needs_recovery={eq_sum.get('needs_recovery_pages', 0)}. "
                f"Zero budget reservations or provider calls were made."
            ),
            analyzed_pages_count=0,
            chunks_count=0,
            omitted_pages_count=len(omitted_reasons),
            omitted_pages_reasons=omitted_reasons,
        )
        store.save_analysis_record(rec)
        return rec

    # 2. Durable Research Budget Cycle & Server-side Operator Authorization Check
    budget_store = store.get_budget_store()
    cycle = budget_store.get_or_create_active_cycle(candidate_id, operator_id=operator_id)
    effective_budget_cap: Optional[float] = max_approved_budget_usd
    if require_auth:
        is_auth, auth_budget, auth_err = verify_analysis_auth_token(
            auth_token=auth_token,
            candidate_id=candidate_id,
            snapshot_id=snapshot.snapshot_id,
            provider=pid,
            model=effective_model,
            mark_used=True,
            budget_store=budget_store,
            cycle_id=cycle.cycle_id,
            operator_id=operator_id,
        )
        if not is_auth:
            rec = CompanyAnalysisRecord(
                analysis_id=analysis_id,
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                provider=pid,
                model=effective_model,
                created_at=now_iso,
                status="UNAUTHORIZED",
                proposed_fields={},
                diagnostic_info=f"Authorization rejected: {auth_err}",
            )
            store.save_analysis_record(rec)
            return rec

        # Authoritative budget extraction from token: caller budget can NEVER disable or override token ceiling
        if auth_budget is not None:
            if effective_budget_cap is not None:
                effective_budget_cap = min(effective_budget_cap, auth_budget)
            else:
                effective_budget_cap = auth_budget

    # 2B. Unified Pre-Dispatch Governance, Entitlement, Pricing, Quota & Budget Admission (PHASE-02M-03/04)
    from sales_engine.llm_gateway.provider_governance import (
        ProviderAccountStore,
        ProviderQuotaStore,
        evaluate_pre_dispatch_admission,
    )
    from sales_engine.llm_gateway.six_provider_registry import ProviderTransport

    acct_store = ProviderAccountStore(store.db_path)
    acct_cfg = acct_store.get_effective_config(pid)
    has_explicit_cfg = False
    if store.db_path.exists():
        try:
            with sqlite3.connect(str(store.db_path)) as _c_chk:
                _r_chk = _c_chk.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_account_configs';"
                ).fetchone()
                if _r_chk:
                    has_explicit_cfg = bool(
                        _c_chk.execute(
                            "SELECT 1 FROM provider_account_configs WHERE provider_id = ? AND is_draft = 0;",
                            (pid,),
                        ).fetchone()
                    )
        except Exception:
            has_explicit_cfg = False

    allow_mock_adm = bool(gateway_override is not None and not has_explicit_cfg)
    if allow_mock_adm and pid != "gemini":
        from sales_engine.llm_gateway.provider_governance import AccountTier, ProviderAccountConfig, ProviderQuotaConfig, UsagePolicy
        acct_cfg = ProviderAccountConfig(
            provider_id=pid,
            account_tier=AccountTier.PAID,
            usage_policy=UsagePolicy.PAID_AUTHORIZED,
            entitlement_verified=True,
            quota=ProviderQuotaConfig(rpm=60, tpm=1_000_000, rpd=1500),
        )
    quota_store = ProviderQuotaStore(store.db_path)
    bview_adm = budget_store.get_operator_budget_view(
        candidate_id,
        snapshot_id=snapshot.snapshot_id,
        provider=pid,
        model=effective_model,
    )
    schema_chars_adm = len(json.dumps(LEAD_REGISTER_13_FIELDS_SCHEMA, separators=(",", ":")))
    first_chunk_chars = len(chunks[0]["text"]) + 1250 + schema_chars_adm
    env_var_adm = "GEMINI_API_KEY" if pid == "gemini" else f"{pid.upper()}_API_KEY"
    key_for_adm = api_key or os.environ.get(env_var_adm) or ""
    transport_enum = None
    if transport:
        try:
            transport_enum = ProviderTransport(transport.strip().lower())
        except ValueError:
            transport_enum = None

    adm_result = evaluate_pre_dispatch_admission(
        provider_id=pid,
        model_id=effective_model,
        account_cfg=acct_cfg,
        serialized_input_chars=first_chunk_chars,
        max_output_tokens=2500,
        transport=transport_enum,
        requires_json_schema=True,
        quota_store=quota_store,
        company_available_micro_usd=bview_adm["available_budget_micro_usd"],
        has_blocking_uncertain_attempt=bool(bview_adm["uncertain_replay_state"]["blocked"]),
        uncertain_replay_approved=bool(uncertain_replay_approval),
        api_key_for_cooldown=key_for_adm,
        allow_mock_unverified=allow_mock_adm,
    )
    if not adm_result.get("admitted"):
        adm_reason = adm_result.get("reason") or "Blocked by provider governance admission."
        low_reason = adm_reason.lower()
        if "budget exhausted" in low_reason:
            adm_status = "RESEARCH_BUDGET_EXHAUSTED"
        elif "uncertain" in low_reason:
            adm_status = "TIMEOUT"
            adm_reason = f"Refusing silent replay without explicit operator authorization: {adm_reason}"
        else:
            adm_status = "BLOCKED_GOVERNANCE"
        b_stat_out = budget_store.get_cycle_status(
            cycle.cycle_id,
            stricter_cap_micro_usd=usd_to_micro_floor(effective_budget_cap) if effective_budget_cap is not None else None,
        )
        if adm_status == "TIMEOUT":
            b_stat_out["uncertain_replay_blocked_reason"] = adm_reason
        rec = CompanyAnalysisRecord(
            analysis_id=analysis_id,
            candidate_id=candidate_id,
            snapshot_id=snapshot.snapshot_id,
            provider=pid,
            model=effective_model,
            created_at=now_iso,
            status=adm_status,
            proposed_fields={},
            diagnostic_info=adm_reason,
            cycle_id=cycle.cycle_id,
            budget_level=cycle.budget_level,
            authorized_cap_micro_usd=cycle.authorized_cap_micro_usd,
            budget_status=b_stat_out,
        )
        store.save_analysis_record(rec)
        return rec

    # 3. Build Gateway and verify credentials
    if gateway_override:
        gw = gateway_override
    else:
        env_var = "GEMINI_API_KEY" if pid == "gemini" else f"{pid.upper()}_API_KEY"
        key_val = api_key or os.environ.get(env_var)
        if not key_val or not key_val.strip():
            logger.warning(f"LLM provider '{pid}' is not configured: missing {env_var}.")
            diag_info = f"Provider '{pid}' is not configured. Missing environment variable {env_var}."
            if pid == "gemini":
                diag = diagnose_gemini_credential_status()
                diag_info = f"Gemini status [{diag['status']}]: {diag['message']}"

            rec = CompanyAnalysisRecord(
                analysis_id=analysis_id,
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                provider=pid,
                model=effective_model,
                created_at=now_iso,
                status="NOT_CONFIGURED",
                proposed_fields={},
                diagnostic_info=diag_info,
            )
            store.save_analysis_record(rec)
            return rec

        try:
            gw, effective_model = build_analysis_gateway(
                provider_id=pid,
                model=model,
                api_key=api_key,
            )
        except Exception as e:
            rec = CompanyAnalysisRecord(
                analysis_id=analysis_id,
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                provider=pid,
                model=effective_model,
                created_at=now_iso,
                status="NOT_CONFIGURED",
                proposed_fields={},
                diagnostic_info=f"Failed to initialize provider '{pid}': {e}",
            )
            store.save_analysis_record(rec)
            return rec

    # 4. Multi-pass Chunking: chunks already partitioned and verified non-empty in Step 1B

    system_prompt = (
        "You are an expert, meticulous engineering CRM research analyst for pyBIM. "
        "Your task is to extract authoritative facts from the provided corporate website documents "
        "into the pyBIM 13-field Lead Register schema.\n\n"
        "RULES:\n"
        "1. STRICT FACTUAL GROUNDING: Extract ONLY what is explicitly stated in the documents. "
        "If a field cannot be definitively proven from the text, its value MUST be 'Not Found', "
        "confidence MUST be 0.0, and evidence_excerpt MUST be empty.\n"
        "2. ZERO FABRICATION: NEVER manufacture or hallucinate VAT / P.IVA numbers, phone numbers, "
        "email addresses, key people, job links, or tender opportunities.\n"
        "3. COMPANY IDENTITY: The company being researched is '{company_name}' ({canonical_domain}). "
        "Do NOT confuse it with clients, partners, suppliers, or software vendors mentioned in portfolio or text.\n"
        "4. HYPOTHESES: Distinguish observed facts (is_hypothesis=false) from analytical hypotheses (is_hypothesis=true). "
        "Priority rationale and subcontracting opportunity hypotheses must have is_hypothesis=true.\n"
        "5. Output valid JSON strictly conforming to the requested response schema."
    ).format(company_name=snapshot.company_name, canonical_domain=snapshot.canonical_domain)

    # Hard architectural ceilings to prevent runaway execution
    MAX_ALLOWED_CHUNKS = 5
    MAX_TOTAL_OUTPUT_TOKENS = 12_500  # 5 calls * 2,500 max output tokens
    RESEARCH_MAX_OUTPUT_TOKENS = 2500
    _SERIALIZED_13_FIELD_SCHEMA_CHARS = len(
        json.dumps(LEAD_REGISTER_13_FIELDS_SCHEMA, separators=(",", ":"))
    )

    def estimate_research_request_tokens(
        user_prompt: str,
        system_prompt: str = "",
        response_schema: Optional[Dict[str, Any]] = None,
        max_output_tokens: int = RESEARCH_MAX_OUTPUT_TOKENS,
    ) -> Tuple[int, int]:
        schema_chars = (
            _SERIALIZED_13_FIELD_SCHEMA_CHARS
            if response_schema is LEAD_REGISTER_13_FIELDS_SCHEMA
            else (len(json.dumps(response_schema, separators=(",", ":"))) if response_schema else 0)
        )
        total_chars = len(user_prompt or "") + len(system_prompt or "") + schema_chars
        est_input_tokens = math.ceil(total_chars / 4.0) + 250
        return est_input_tokens, int(max_output_tokens)
    SCHEMA_VERSION = "2.1.0"
    PROMPT_VERSION = "2.1.0"

    chunk_plan = plan_provider_aware_chunks(
        eligible_pages,
        provider_id=pid,
        model_id=effective_model,
        system_prompt=system_prompt,
        response_schema=LEAD_REGISTER_13_FIELDS_SCHEMA,
        research_mode=eff_rmode,
        target_fields=eff_target_fields,
        transport=transport,
        default_chunk_chars=chunk_size_chars,
    )
    if chunk_plan.get("blocked"):
        rec = CompanyAnalysisRecord(
            analysis_id=analysis_id,
            candidate_id=candidate_id,
            snapshot_id=snapshot.snapshot_id,
            provider=pid,
            model=effective_model,
            created_at=now_iso,
            status="BLOCKED_GOVERNANCE",
            proposed_fields={},
            diagnostic_info=chunk_plan.get("blocking_factor") or "Request exceeds provider-aware chunk bounds.",
        )
        store.save_analysis_record(rec)
        return rec
    if chunk_plan.get("chunks"):
        chunks = chunk_plan["chunks"]

    sel_fp = str(sel_meta.get("selection_plan_fingerprint") or "")
    current_ev_ids = [str(getattr(p, "evidence_id", "")) for p in eligible_pages if getattr(p, "evidence_id", None)]
    # STAB-05B-R (DTA-08): NEVER mark current_ev_ids as analyzed before chunks actually succeed!
    plan_record = store.save_research_plan(
        plan_id=(prior_plan or {}).get("plan_id"),
        plan_version=INCREMENTAL_PLAN_VERSION,
        candidate_id=candidate_id,
        cycle_id=cycle.cycle_id,
        snapshot_id=snapshot.snapshot_id,
        snapshot_checksum=snapshot.content_checksum,
        stage=eff_stage,
        research_mode=eff_rmode,
        target_fields=eff_target_fields,
        initial_evidence_ids=(
            current_ev_ids if eff_stage == "INITIAL" else list((prior_plan or {}).get("initial_evidence_ids") or [])
        ),
        supplementary_evidence_ids=(
            current_ev_ids if eff_stage == "SUPPLEMENTARY" else list((prior_plan or {}).get("supplementary_evidence_ids") or [])
        ),
        analyzed_evidence_ids=list(prior_analyzed_ids),
        selection_plan_fingerprint=sel_fp,
        provider=pid,
        model=effective_model,
        transport=chunk_plan.get("transport"),
        pricing_version=chunk_plan.get("pricing_version"),
        knowledge_provenance=kb_prov_tag.strip() or None,
        status="IN_PROGRESS",
    )
    active_plan_id = plan_record["plan_id"]

    with _get_analysis_lock(candidate_id, snapshot.snapshot_id, pid, effective_model):
        # Query existing chunk checkpoints for candidate, snapshot, provider, model, schema, and prompt (resumability)
        existing_checkpoints = store.get_chunk_checkpoints(
            candidate_id=candidate_id,
            snapshot_id=snapshot.snapshot_id,
            provider=pid,
            model=effective_model,
            schema_version=SCHEMA_VERSION,
            prompt_version=PROMPT_VERSION,
            snapshot_checksum=snapshot.content_checksum,
        )
        checkpoint_map = {
            (cp.chunk_index, cp.chunk_hash): cp
            for cp in existing_checkpoints
            if cp.provider == pid
            and cp.model == effective_model
            and cp.schema_version == SCHEMA_VERSION
            and cp.prompt_version == PROMPT_VERSION
            and cp.snapshot_checksum == snapshot.content_checksum
        }

        aggregated_proposals: Dict[str, Any] = {}
        total_input_tokens = 0
        total_output_tokens = 0
        raw_responses: List[str] = []
        overall_status = "SUCCESS"
        diag_msgs: List[str] = []
        executed_chunks_count = 0
        physical_attempts_total = 0
        resumed_chunks_count = 0
        planned_evidence_ids: List[str] = []
        dispatched_evidence_ids: List[str] = []
        dispatched_urls: List[str] = []
        first_req_fp: Optional[str] = None
        ev_url_lookup = {
            str(getattr(p, "evidence_id", "")): (getattr(p, "resolved_url", None) or getattr(p, "requested_url", None) or "")
            for p in eligible_pages
            if getattr(p, "evidence_id", None)
        }
        stricter_cap_micro: Optional[int] = (
            usd_to_micro_floor(effective_budget_cap) if effective_budget_cap is not None else None
        )
        budget_exhaustion_reason: Optional[str] = None
        uncertain_blocked_reason: Optional[str] = None
        last_est_chunk_micro: int = 0

        # Hydrate and strictly revalidate completed checkpoints first (P0-2 / STAB-05C-FIN Section 9 & 10)
        # Support manual cross-provider continuation when eff_rmode != 'CROSS_CHECK' by reusing
        # compatible COMPLETED checkpoints on the exact same snapshot_checksum, schema_version,
        # prompt_version, and evidence set without unnecessarily re-dispatching completed pages.
        all_snap_completed_cps: List[Any] = []
        if eff_rmode != "CROSS_CHECK" and hasattr(store, "list_completed_chunks_for_snapshot"):
            try:
                all_snap_completed_cps = store.list_completed_chunks_for_snapshot(
                    candidate_id=candidate_id,
                    snapshot_id=snapshot.snapshot_id,
                    snapshot_checksum=snapshot.content_checksum,
                    schema_version=SCHEMA_VERSION,
                    prompt_version=PROMPT_VERSION,
                )
            except Exception:
                all_snap_completed_cps = []

        valid_reusable_chunks = set()
        for c in chunks:
            c_hash = hashlib.sha256(c["text"].encode("utf-8")).hexdigest()
            c_ev_ids = list(c.get("evidence_ids") or current_ev_ids)
            for _eid in c_ev_ids:
                if _eid not in planned_evidence_ids:
                    planned_evidence_ids.append(_eid)
            req_fp = compute_request_fingerprint(
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                snapshot_checksum=snapshot.content_checksum,
                selection_plan_fingerprint=sel_fp,
                evidence_ids=c_ev_ids,
                research_mode=eff_rmode,
                requested_fields=eff_target_fields,
                provider=pid,
                model=effective_model,
                transport=str(chunk_plan.get("transport") or "auto"),
                schema_version=SCHEMA_VERSION,
                prompt_version=PROMPT_VERSION,
                chunk_hash=c_hash,
            )
            cp = checkpoint_map.get((c["chunk_index"], c_hash))
            if cp:
                cp_rfp = getattr(cp, "request_fingerprint", None)
                if cp_rfp and cp_rfp != req_fp:
                    cp = None
                elif cp_rfp is None and eff_rmode != "FULL_RESEARCH":
                    cp = None
            is_cross_provider_reuse = False
            if (not cp or cp.status != "COMPLETED") and eff_rmode != "CROSS_CHECK" and all_snap_completed_cps:
                c_ev_set = set(c_ev_ids)
                for cand_cp in all_snap_completed_cps:
                    if cand_cp.status != "COMPLETED" or not cand_cp.proposed_fields:
                        continue
                    cand_ev_list = []
                    if getattr(cand_cp, "evidence_ids_json", None):
                        try:
                            cand_ev_list = json.loads(cand_cp.evidence_ids_json)
                        except Exception:
                            cand_ev_list = []
                    cand_ev_set = set(cand_ev_list)
                    if cand_cp.chunk_hash == c_hash or (c_ev_set and cand_ev_set and c_ev_set.issubset(cand_ev_set)):
                        cp = cand_cp
                        is_cross_provider_reuse = (
                            (cand_cp.provider or "").lower() != pid
                            or (cand_cp.model or "") != effective_model
                        )
                        break

            if cp and cp.status == "COMPLETED":
                is_valid, reject_reason = validate_chunk_checkpoint_integrity(
                    cp=cp,
                    expected_chunk_hash=cp.chunk_hash if is_cross_provider_reuse else c_hash,
                    snapshot_checksum=snapshot.content_checksum,
                    expected_provider=(cp.provider or pid) if is_cross_provider_reuse else pid,
                    expected_model=(cp.model or effective_model) if is_cross_provider_reuse else effective_model,
                    expected_schema_version=SCHEMA_VERSION,
                    expected_prompt_version=PROMPT_VERSION,
                )
                if is_valid:
                    logger.info(
                        f"Resuming analysis: chunk {c['chunk_index']} valid and verified "
                        f"(hash: {c_hash[:8]}, cross_provider_reuse={is_cross_provider_reuse}, source_provider={cp.provider})."
                    )
                    valid_reusable_chunks.add((c["chunk_index"], c_hash))
                    resumed_chunks_count += 1
                    total_input_tokens += (cp.input_tokens or 0)
                    total_output_tokens += (cp.output_tokens or 0)
                    if cp.raw_response:
                        raw_responses.append(cp.raw_response)
                    if cp.proposed_fields:
                        aggregated_proposals = merge_field_proposals(aggregated_proposals, cp.proposed_fields)
                else:
                    logger.warning(
                        f"Rejecting historical completed checkpoint for chunk {c['chunk_index']}: {reject_reason}. "
                        f"Will re-execute chunk."
                    )

        for c in chunks:
            c_hash = hashlib.sha256(c["text"].encode("utf-8")).hexdigest()
            # Skip if already verified as valid completed chunk
            if (c["chunk_index"], c_hash) in valid_reusable_chunks:
                continue

            # Refuse silent replay of uncertain attempts / UNCERTAIN_TIMEOUT checkpoints.
            # A fresh financial auth_token alone never authorizes uncertain replay.
            existing_cp = checkpoint_map.get((c["chunk_index"], c_hash))
            uncertain_res = budget_store.get_latest_uncertain_reservation(
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                chunk_index=c["chunk_index"],
                chunk_hash=c_hash,
            )
            replay_of_res_id: Optional[str] = None
            replay_approval_dict: Optional[Dict[str, str]] = None
            if uncertain_res is not None:
                if (
                    isinstance(uncertain_replay_approval, dict)
                    and uncertain_replay_approval.get("approval_id")
                    and uncertain_replay_approval.get("nonce")
                ):
                    replay_of_res_id = uncertain_res["reservation_id"]
                    replay_approval_dict = uncertain_replay_approval
                else:
                    uncertain_blocked_reason = (
                        f"Chunk {c['chunk_index']} has prior uncertain attempt ({uncertain_res['reservation_id']}); "
                        f"refusing silent replay without explicit single-use operator replay approval."
                    )
                    logger.warning(uncertain_blocked_reason)
                    overall_status = "TIMEOUT"
                    diag_msgs.append(uncertain_blocked_reason)
                    break
            elif existing_cp and existing_cp.status == "UNCERTAIN_TIMEOUT" and not allow_replay_uncertain:
                uncertain_blocked_reason = (
                    f"Chunk {c['chunk_index']} has prior UNCERTAIN_TIMEOUT checkpoint; "
                    f"refusing silent replay without explicit operator authorization."
                )
                logger.warning(uncertain_blocked_reason)
                overall_status = "TIMEOUT"
                diag_msgs.append(uncertain_blocked_reason)
                break

            # Enforce provider-call ceiling
            if executed_chunks_count >= MAX_ALLOWED_CHUNKS:
                logger.warning(f"Reached maximum allowed chunk calls ({MAX_ALLOWED_CHUNKS}). Terminating analysis loop safely.")
                diag_msgs.append(f"Reached chunk call ceiling ({MAX_ALLOWED_CHUNKS}). Remaining chunks omitted.")
                break

            # Enforce output token ceiling
            if total_output_tokens >= MAX_TOTAL_OUTPUT_TOKENS:
                logger.warning(f"Reached maximum output token ceiling ({MAX_TOTAL_OUTPUT_TOKENS}). Terminating safely.")
                diag_msgs.append(f"Reached output token ceiling ({MAX_TOTAL_OUTPUT_TOKENS}).")
                break

            mode_instructions = build_mode_task_instructions(
                research_mode=eff_rmode,
                target_fields=eff_target_fields,
                claims_to_verify=claims_to_verify,
            )
            user_prompt = (
                f"Analyze the following official website documents for '{snapshot.company_name}' "
                f"(domain: {snapshot.canonical_domain}) [Chunk {c['chunk_index']}/{len(chunks)}] "
                f"and extract the 13 Lead Register fields in JSON:\n\n"
                f"{mode_instructions}\n\n"
                f"{c['text']}\n\n"
                f"Output valid JSON conforming to the schema."
            )

            # Durable Pre-Dispatch Adaptive Budget Check (exact integer micro-USD)
            est_chunk_inp, est_chunk_out = estimate_research_request_tokens(
                user_prompt=user_prompt,
                system_prompt=system_prompt,
                response_schema=LEAD_REGISTER_13_FIELDS_SCHEMA,
                max_output_tokens=RESEARCH_MAX_OUTPUT_TOKENS,
            )
            est_chunk_micro = calculate_cost_micro_usd(
                input_tokens=est_chunk_inp,
                output_tokens=est_chunk_out,
                provider=pid,
                model=effective_model,
            )
            last_est_chunk_micro = est_chunk_micro
            pre_bstatus = budget_store.get_cycle_status(
                cycle.cycle_id,
                stricter_cap_micro_usd=stricter_cap_micro,
                estimated_next_attempt_micro_usd=est_chunk_micro,
            )
            if pre_bstatus["legacy_has_unbounded_exposure"]:
                budget_exhaustion_reason = "LEGACY_UNBOUNDED_EXPOSURE"
                overall_status = "RESEARCH_BUDGET_EXHAUSTED"
                diag_msgs.append(
                    f"Aborting before chunk {c['chunk_index']}: historical exposure cannot be bounded safely "
                    f"(LEGACY_UNBOUNDED_EXHAUSTED). Explicit review and reconciliation required."
                )
                break
            if (
                pre_bstatus["confirmed_cost_micro_usd"]
                + pre_bstatus["unsettled_potential_micro_usd"]
                + est_chunk_micro
                > pre_bstatus["authorized_cap_micro_usd"]
            ):
                budget_exhaustion_reason = "RESEARCH_BUDGET_EXHAUSTED"
                overall_status = "RESEARCH_BUDGET_EXHAUSTED"
                diag_msgs.append(
                    f"RESEARCH_BUDGET_EXHAUSTED before chunk {c['chunk_index']}: "
                    f"confirmed=${pre_bstatus['confirmed_cost_usd']:.6f}, "
                    f"unsettled=${pre_bstatus['unsettled_potential_usd']:.6f}, "
                    f"next_est=${pre_bstatus['estimated_next_attempt_usd']:.6f} > "
                    f"ceiling=${pre_bstatus['authorized_cap_usd']:.6f} ({cycle.budget_level})."
                )
                break

            def _retry_budget_check(
                _next_attempt_num: int,
                _est_micro: int = est_chunk_micro,
                _est_inp: int = est_chunk_inp,
            ) -> bool:
                if require_auth and effective_budget_cap is None:
                    return False
                ok_q_chk, _, _ = quota_store.check_quota_admission(
                    provider_id=pid,
                    model_id=effective_model,
                    quota_cfg=acct_cfg.quota,
                    projected_tokens=_est_inp + RESEARCH_MAX_OUTPUT_TOKENS,
                    require_known_limits=not allow_mock_adm,
                )
                if not ok_q_chk:
                    return False
                st = budget_store.get_cycle_status(
                    cycle.cycle_id,
                    stricter_cap_micro_usd=stricter_cap_micro,
                    estimated_next_attempt_micro_usd=_est_micro,
                )
                if st["legacy_has_unbounded_exposure"]:
                    return False
                return (
                    st["confirmed_cost_micro_usd"]
                    + st["unsettled_potential_micro_usd"]
                    + _est_micro
                    <= st["authorized_cap_micro_usd"]
                )

            # Resolve optional global BudgetLedger for per-attempt linked reservations
            # (only when gateway does not already wrap execution in RuntimeGuard, avoiding double reservation)
            active_global_ledger = (
                None
                if getattr(gw, "runtime_guard", None) is not None
                else _resolve_global_budget_ledger(global_budget_ledger)
            )
            global_research_candidate = (
                _build_research_model_candidate(pid, effective_model)
                if active_global_ledger is not None
                else None
            )
            linked_global_res_map: Dict[str, str] = {}
            linked_quota_res_map: Dict[str, str] = {}
            chunk_reserved_attempts = {"count": 0}

            def _attempt_reserve_fn(
                attempt_num: int,
                _c_idx: int = c["chunk_index"],
                _c_hash: str = c_hash,
                _est_micro: int = est_chunk_micro,
                _est_inp: int = est_chunk_inp,
                _replay_of: Optional[str] = replay_of_res_id,
                _replay_appr: Optional[Dict[str, str]] = replay_approval_dict,
                _u_prompt: str = user_prompt,
            ):
                if require_auth and effective_budget_cap is None:
                    return False, None, {"budget_exhaustion_reason": "FINANCIAL_BUDGET_EXHAUSTED"}

                ok_q_res, err_q_res, q_ev_id = quota_store.reserve_quota_slot(
                    provider_id=pid,
                    model_id=effective_model,
                    quota_cfg=acct_cfg.quota,
                    projected_tokens=_est_inp + RESEARCH_MAX_OUTPUT_TOKENS,
                    require_known_limits=not allow_mock_adm,
                )
                if not ok_q_res:
                    return False, None, {
                        "budget_exhaustion_reason": "PROVIDER_QUOTA_EXHAUSTED",
                        "quota_error": err_q_res,
                    }

                g_res_id: Optional[str] = None
                if active_global_ledger is not None and global_research_candidate is not None:
                    try:
                        g_req = LLMRequest(
                            request_id=f"{analysis_id}:c{_c_idx}:a{attempt_num}",
                            task_id="company_research_13_field_extraction",
                            prompt=_u_prompt,
                            system_prompt=system_prompt,
                            provider=pid,
                            model=effective_model,
                            max_output_tokens=2500,
                            timeout_seconds=90.0,
                        )
                        g_res = active_global_ledger.reserve(
                            request=g_req,
                            candidate=global_research_candidate,
                            declared_input_tokens=_est_inp,
                        )
                        g_res_id = g_res.reservation_id
                    except Exception as g_exc:
                        if q_ev_id:
                            quota_store.release_quota_slot(q_ev_id)
                        return False, None, {
                            "budget_exhaustion_reason": "GLOBAL_BUDGET_EXHAUSTED",
                            "global_budget_error": str(g_exc),
                        }

                ok, res_id, st = budget_store.reserve_attempt(
                    cycle_id=cycle.cycle_id,
                    attempt_key=f"{analysis_id}:c{_c_idx}:a{attempt_num}",
                    analysis_id=analysis_id,
                    candidate_id=candidate_id,
                    snapshot_id=snapshot.snapshot_id,
                    chunk_index=_c_idx,
                    chunk_hash=_c_hash,
                    attempt_number=attempt_num,
                    provider=pid,
                    model=effective_model,
                    estimated_max_micro_usd=_est_micro,
                    authorization_ref=analysis_id,
                    global_reservation_id=g_res_id,
                    stricter_cap_micro_usd=stricter_cap_micro,
                    replay_of_reservation_id=_replay_of if attempt_num == 1 else None,
                    replay_approval_id=(_replay_appr.get("approval_id") if _replay_appr and attempt_num == 1 else None),
                    replay_approval_nonce=(_replay_appr.get("nonce") if _replay_appr and attempt_num == 1 else None),
                    replay_approval_operator_id=(
                        _replay_appr.get("operator_id") if _replay_appr and attempt_num == 1 else None
                    ),
                )
                if not ok:
                    if q_ev_id:
                        quota_store.release_quota_slot(q_ev_id)
                    if g_res_id and active_global_ledger is not None:
                        active_global_ledger.cancel_reservation(
                            g_res_id,
                            reason_code=str(st.get("budget_exhaustion_reason") or "RESEARCH_RESERVE_FAILED"),
                        )
                    return False, None, st
                if g_res_id and res_id:
                    linked_global_res_map[res_id] = g_res_id
                if q_ev_id and res_id:
                    linked_quota_res_map[res_id] = q_ev_id
                chunk_reserved_attempts["count"] += 1
                return True, res_id, st

            def _attempt_settle_fn(
                res_id: str,
                outcome: str,
                details: Dict[str, Any],
            ) -> None:
                g_res_id = linked_global_res_map.pop(res_id, None)
                q_ev_id = linked_quota_res_map.pop(res_id, None)
                if outcome == "CONFIRMED":
                    raw_in = details.get("input_tokens")
                    raw_out = details.get("output_tokens")
                    if raw_in is None or raw_out is None:
                        budget_store.settle_uncertain(
                            res_id,
                            outcome_reason=str(details.get("reason") or "HTTP_200_USAGE_MISSING"),
                        )
                        if g_res_id and active_global_ledger is not None:
                            active_global_ledger.mark_reservation_failed(
                                g_res_id,
                                error_code="HTTP_200_USAGE_MISSING",
                                dispatched=True,
                            )
                        return
                    in_tok = int(raw_in)
                    out_tok = int(raw_out)
                    conf_micro = calculate_cost_micro_usd(
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        provider=pid,
                        model=effective_model,
                    )
                    budget_store.settle_confirmed(
                        res_id,
                        confirmed_micro_usd=conf_micro,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        outcome_reason=str(details.get("reason") or "HTTP_200_CONFIRMED"),
                    )
                    if q_ev_id:
                        quota_store.settle_quota_slot(q_ev_id, actual_tokens=in_tok + out_tok, paid_equivalent_micro_usd=conf_micro)
                    if g_res_id and active_global_ledger is not None and global_research_candidate is not None:
                        active_global_ledger.reconcile_response(
                            reservation_id=g_res_id,
                            response=LLMResponse(
                                content="{}",
                                provider=pid,
                                model=effective_model,
                                task_id="company_research_13_field_extraction",
                                request_id=res_id,
                                input_tokens=in_tok,
                                output_tokens=out_tok,
                            ),
                            candidate=global_research_candidate,
                        )
                elif outcome == "RELEASED":
                    reason_str = str(details.get("reason") or "RELEASED_NO_CHARGE")
                    budget_store.settle_released(
                        res_id,
                        outcome_reason=reason_str,
                    )
                    if q_ev_id:
                        quota_store.release_quota_slot(q_ev_id)
                    if g_res_id and active_global_ledger is not None:
                        active_global_ledger.cancel_reservation(g_res_id, reason_code=reason_str)
                else:
                    reason_str = str(details.get("reason") or "UNCERTAIN_USAGE")
                    budget_store.settle_uncertain(
                        res_id,
                        outcome_reason=reason_str,
                    )
                    if g_res_id and active_global_ledger is not None:
                        active_global_ledger.mark_reservation_failed(
                            g_res_id,
                            error_code=reason_str,
                            dispatched=True,
                        )

            req = LLMRequest(
                task_id="company_research_13_field_extraction",
                prompt=user_prompt,
                system_prompt=system_prompt,
                provider=pid,
                model=effective_model,
                response_schema=LEAD_REGISTER_13_FIELDS_SCHEMA,
                temperature=0.0,
                max_output_tokens=RESEARCH_MAX_OUTPUT_TOKENS,
                timeout_seconds=90.0,
                metadata={
                    "retry_budget_check": _retry_budget_check,
                    "attempt_reserve_fn": _attempt_reserve_fn,
                    "attempt_settle_fn": _attempt_settle_fn,
                },
            )

            chunk_record_id = f"chk_{analysis_id}_{c['chunk_index']}"
            now_chk = datetime.now(timezone.utc).isoformat()
            if pid == "gemini" and effective_inter_chunk_delay > 0.0 and executed_chunks_count > 0:
                logger.info(
                    "Applying Gemini inter-chunk pacing delay of %.2fs before chunk %d/%d.",
                    effective_inter_chunk_delay,
                    c["chunk_index"],
                    len(chunks),
                )
                time.sleep(effective_inter_chunk_delay)
            try:
                executed_chunks_count += 1
                if first_req_fp is None:
                    first_req_fp = req_fp
                for _eid in c_ev_ids:
                    if _eid not in dispatched_evidence_ids:
                        dispatched_evidence_ids.append(_eid)
                        _u = ev_url_lookup.get(_eid)
                        if _u and _u not in dispatched_urls:
                            dispatched_urls.append(_u)
                resp: LLMResponse = gw.generate(req)
                ok_diag = (getattr(resp, "raw_metadata", None) or {}).get("reliability_diagnostics") if isinstance(getattr(resp, "raw_metadata", None), dict) else None
                chunk_attempts_used = int((ok_diag or {}).get("attempts_made") or chunk_reserved_attempts["count"] or 1)
                physical_attempts_total += chunk_attempts_used
                if not linked_quota_res_map:
                    try:
                        tok_used = (getattr(resp, "input_tokens", 0) or 0) + (getattr(resp, "output_tokens", 0) or 0)
                        quota_store.record_usage(
                            provider_id=pid,
                            model_id=effective_model,
                            quota_cfg=acct_cfg.quota,
                            token_count=max(1, tok_used),
                        )
                    except Exception:
                        pass
            except LLMNotConfiguredError as e:
                rec = CompanyAnalysisRecord(
                    analysis_id=analysis_id,
                    candidate_id=candidate_id,
                    snapshot_id=snapshot.snapshot_id,
                    provider=pid,
                    model=effective_model,
                    created_at=now_iso,
                    status="NOT_CONFIGURED",
                    proposed_fields={},
                    diagnostic_info=f"LLM Gateway not configured: {e}",
                )
                store.save_analysis_record(rec)
                return rec
            except LLMTimeoutError as e:
                rel_t = getattr(e, "reliability_diagnostics", None)
                physical_attempts_total += int((rel_t or {}).get("attempts_made") if isinstance(rel_t, dict) and rel_t.get("attempts_made") is not None else (chunk_reserved_attempts["count"] or 1))
                cat = getattr(e, "timeout_category", "REQUEST_TIMEOUT")
                logger.error(f"LLM analysis timed out on chunk {c['chunk_index']} ({cat}): {e}")
                overall_status = "TIMEOUT"
                diag_msgs.append(f"Chunk {c['chunk_index']} timed out ({cat}): {e}")
                # Persist UNCERTAIN_TIMEOUT checkpoint
                timeout_chk = AnalysisChunkRecord(
                    chunk_record_id=chunk_record_id,
                    analysis_id=analysis_id,
                    candidate_id=candidate_id,
                    snapshot_id=snapshot.snapshot_id,
                    snapshot_checksum=snapshot.content_checksum,
                    chunk_index=c["chunk_index"],
                    total_chunks=len(chunks),
                    chunk_hash=c_hash,
                    provider=pid,
                    model=effective_model,
                    schema_version=SCHEMA_VERSION,
                    prompt_version=PROMPT_VERSION,
                    status="UNCERTAIN_TIMEOUT",
                    created_at=now_chk,
                    error_message=f"Timeout ({cat}): {e}",
                )
                store.save_chunk_checkpoint(timeout_chk)
                break
            except Exception as e:
                logger.error(f"LLM analysis execution failed on chunk {c['chunk_index']}: {e}", exc_info=True)
                rel_diag = getattr(e, "reliability_diagnostics", None)
                physical_attempts_total += int((rel_diag or {}).get("attempts_made") if isinstance(rel_diag, dict) and rel_diag.get("attempts_made") is not None else chunk_reserved_attempts["count"])
                is_uncertain = bool(isinstance(rel_diag, dict) and rel_diag.get("uncertain_execution"))
                diag_suffix = ""
                if isinstance(rel_diag, dict):
                    exh_r = rel_diag.get("retry_exhaustion_reason")
                    if exh_r in (
                        "RESEARCH_BUDGET_EXHAUSTED",
                        "LEGACY_UNBOUNDED_EXPOSURE",
                        "FINANCIAL_BUDGET_EXHAUSTED",
                        "GLOBAL_BUDGET_EXHAUSTED",
                    ):
                        budget_exhaustion_reason = (
                            "RESEARCH_BUDGET_EXHAUSTED" if exh_r == "FINANCIAL_BUDGET_EXHAUSTED" else str(exh_r)
                        )
                    elif exh_r == "UNCERTAIN_REPLAY_NOT_APPROVED":
                        uncertain_blocked_reason = (
                            (rel_diag.get("budget_status") or {}).get("uncertain_replay_blocked_reason")
                            or "Uncertain replay approval rejected."
                        )
                    diag_suffix = (
                        f" [class={rel_diag.get('error_classification')}, "
                        f"attempts={rel_diag.get('attempts_made')}/{rel_diag.get('max_attempts')}, "
                        f"reason={rel_diag.get('retry_exhaustion_reason')}, "
                        f"cooldown={rel_diag.get('cooldown_active')}, "
                        f"next_retry={rel_diag.get('next_eligible_retry_utc')}, "
                        f"usage={rel_diag.get('usage_certainty')}]"
                    )
                if budget_exhaustion_reason:
                    overall_status = "RESEARCH_BUDGET_EXHAUSTED"
                elif uncertain_blocked_reason:
                    overall_status = "TIMEOUT"
                else:
                    overall_status = "TIMEOUT" if is_uncertain else "FAILED"
                diag_msgs.append(f"Chunk {c['chunk_index']} failed: {e}{diag_suffix}")
                fail_chk = AnalysisChunkRecord(
                    chunk_record_id=chunk_record_id,
                    analysis_id=analysis_id,
                    candidate_id=candidate_id,
                    snapshot_id=snapshot.snapshot_id,
                    snapshot_checksum=snapshot.content_checksum,
                    chunk_index=c["chunk_index"],
                    total_chunks=len(chunks),
                    chunk_hash=c_hash,
                    provider=pid,
                    model=effective_model,
                    schema_version=SCHEMA_VERSION,
                    prompt_version=PROMPT_VERSION,
                    status="UNCERTAIN_TIMEOUT" if is_uncertain else "FAILED",
                    created_at=now_chk,
                    error_message=f"{e}{diag_suffix}",
                )
                store.save_chunk_checkpoint(fail_chk)
                break

            c_inp = resp.input_tokens or 0
            c_out = resp.output_tokens or 0
            total_input_tokens += c_inp
            total_output_tokens += c_out
            raw_responses.append(resp.content or "")

            chunk_status = "COMPLETED"
            chunk_err_msg: Optional[str] = None

            # Check for model truncation / finish reason
            if resp.finish_reason and resp.finish_reason.lower() in ("length", "max_tokens"):
                chunk_status = "TRUNCATED"
                chunk_err_msg = f"Chunk {c['chunk_index']} truncated by provider (finish_reason: {resp.finish_reason})."
                if overall_status == "SUCCESS":
                    overall_status = "SCHEMA_INVALID"
                diag_msgs.append(chunk_err_msg)

            # Parse chunk JSON
            raw_text = resp.content or ""
            chunk_parsed: Dict[str, Any] = {}
            try:
                if resp.parsed_json:
                    chunk_parsed = resp.parsed_json
                else:
                    clean_json = raw_text.strip()
                    if clean_json.startswith("```json"):
                        clean_json = clean_json[7:]
                    elif clean_json.startswith("```"):
                        clean_json = clean_json[3:]
                    if clean_json.endswith("```"):
                        clean_json = clean_json[:-3]
                    chunk_parsed = json.loads(clean_json.strip())

                # Handle potential top-level nesting wrappers: e.g. {"lead_register": {...}} or {"fields": {...}}
                if isinstance(chunk_parsed, dict):
                    for wrapper_key in ("lead_register", "fields", "lead_register_fields", "data", "result"):
                        if wrapper_key in chunk_parsed and isinstance(chunk_parsed[wrapper_key], dict):
                            chunk_parsed = chunk_parsed[wrapper_key]
                            break

                # Validate per-chunk schema integrity
                required_13 = list(LEAD_REGISTER_13_FIELDS_SCHEMA["properties"].keys())
                missing_in_chunk = [
                    f for f in required_13
                    if f not in chunk_parsed
                    or not isinstance(chunk_parsed[f], dict)
                    or not all(k in chunk_parsed[f] for k in ("value", "source_url", "confidence", "is_hypothesis"))
                ]
                if missing_in_chunk:
                    chunk_status = "SCHEMA_INVALID"
                    chunk_err_msg = f"Missing required fields in chunk extraction: {missing_in_chunk}"
                    if overall_status == "SUCCESS":
                        overall_status = "SCHEMA_INVALID"
                    diag_msgs.append(chunk_err_msg)
                else:
                    # Only merge proposals from valid chunks
                    aggregated_proposals = merge_field_proposals(aggregated_proposals, chunk_parsed)
            except Exception as e:
                logger.warning(f"Failed to parse chunk {c['chunk_index']} JSON: {e}")
                chunk_status = "SCHEMA_INVALID"
                chunk_err_msg = f"Chunk {c['chunk_index']} JSON parse error: {e}"
                if overall_status == "SUCCESS":
                    overall_status = "SCHEMA_INVALID"
                diag_msgs.append(chunk_err_msg)

            # Compute chunk cost only when actual provider usage is reported
            chunk_cost: Optional[float] = None
            if resp.input_tokens is not None and resp.output_tokens is not None:
                chunk_cost = calculate_cost(
                    input_tokens=c_inp,
                    output_tokens=c_out,
                    provider=pid,
                    model=effective_model,
                )

            # Persist chunk checkpoint with authoritative chunk_status (COMPLETED, TRUNCATED, or SCHEMA_INVALID)
            chunk_chk = AnalysisChunkRecord(
                chunk_record_id=chunk_record_id,
                analysis_id=analysis_id,
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                snapshot_checksum=snapshot.content_checksum,
                chunk_index=c["chunk_index"],
                total_chunks=len(chunks),
                chunk_hash=c_hash,
                provider=pid,
                model=effective_model,
                schema_version=SCHEMA_VERSION,
                prompt_version=PROMPT_VERSION,
                status=chunk_status,
                created_at=now_chk,
                completed_at=datetime.now(timezone.utc).isoformat(),
                input_tokens=c_inp,
                output_tokens=c_out,
                cost_estimate=chunk_cost,
                raw_response=resp.content,
                proposed_fields=chunk_parsed if isinstance(chunk_parsed, dict) else {},
                error_message=chunk_err_msg,
                cycle_id=cycle.cycle_id,
                plan_id=active_plan_id,
                plan_version=INCREMENTAL_PLAN_VERSION,
                batch_stage=eff_stage,
                selection_plan_fingerprint=sel_fp,
                evidence_ids_json=json.dumps(list(c.get("evidence_ids") or current_ev_ids)),
                requested_fields_json=json.dumps(eff_target_fields),
                transport=str(chunk_plan.get("transport") or "auto"),
                task_version=PROMPT_VERSION,
                knowledge_provenance=kb_prov_tag.strip() or None,
                pricing_version=chunk_plan.get("pricing_version"),
                request_fingerprint=compute_request_fingerprint(
                    candidate_id=candidate_id,
                    snapshot_id=snapshot.snapshot_id,
                    snapshot_checksum=snapshot.content_checksum,
                    selection_plan_fingerprint=sel_fp,
                    evidence_ids=list(c.get("evidence_ids") or current_ev_ids),
                    research_mode=eff_rmode,
                    requested_fields=eff_target_fields,
                    provider=pid,
                    model=effective_model,
                    transport=str(chunk_plan.get("transport") or "auto"),
                    schema_version=SCHEMA_VERSION,
                    prompt_version=PROMPT_VERSION,
                    chunk_hash=c_hash,
                ),
            )
            store.save_chunk_checkpoint(chunk_chk)

            if chunk_status != "COMPLETED" and overall_status == "SUCCESS":
                overall_status = chunk_status

    # Validate final 13 fields presence and nested structures
    required_13 = list(LEAD_REGISTER_13_FIELDS_SCHEMA["properties"].keys())
    missing = []
    malformed = []

    for f in required_13:
        if f not in aggregated_proposals or not isinstance(aggregated_proposals[f], dict):
            missing.append(f)
        else:
            f_dict = aggregated_proposals[f]
            # Ensure required nested field keys exist: value, source_url, confidence, is_hypothesis
            if "value" not in f_dict or "source_url" not in f_dict or "confidence" not in f_dict or "is_hypothesis" not in f_dict:
                malformed.append(f)

    if (missing or malformed) and overall_status == "SUCCESS":
        overall_status = "SCHEMA_INVALID"
        err_parts = []
        if missing:
            err_parts.append(f"Missing required fields: {missing}")
        if malformed:
            err_parts.append(f"Malformed nested field schemas: {malformed}")
        diag_msgs.append("; ".join(err_parts))

    # Apply strict source evidence verification (P0-C)
    final_fields = verify_field_evidence_excerpts(snapshot, aggregated_proposals)

    # Check for complete coverage of all planned chunks (P0-3)
    # Re-query all checkpoints strictly matching the active execution contract
    final_checkpoints = store.get_chunk_checkpoints(
        candidate_id=candidate_id,
        snapshot_id=snapshot.snapshot_id,
        provider=pid,
        model=effective_model,
        schema_version=SCHEMA_VERSION,
        prompt_version=PROMPT_VERSION,
        snapshot_checksum=snapshot.content_checksum,
    )
    final_cp_map = {
        (cp.chunk_index, cp.chunk_hash): cp
        for cp in final_checkpoints
        if cp.provider == pid
        and cp.model == effective_model
        and cp.schema_version == SCHEMA_VERSION
        and cp.prompt_version == PROMPT_VERSION
        and cp.snapshot_checksum == snapshot.content_checksum
    }

    # Only count a planned chunk as genuinely completed when its full identity matches:
    # chunk_index, chunk_hash, snapshot_checksum, provider, model, schema/prompt versions,
    # AND satisfies strict output revalidation.
    genuinely_completed_chunk_indices = set()
    for c in chunks:
        c_hash = hashlib.sha256(c["text"].encode("utf-8")).hexdigest()
        if (c["chunk_index"], c_hash) in valid_reusable_chunks:
            genuinely_completed_chunk_indices.add(c["chunk_index"])
            continue
        cp = final_cp_map.get((c["chunk_index"], c_hash))
        if cp and cp.status == "COMPLETED":
            is_valid, _ = validate_chunk_checkpoint_integrity(
                cp=cp,
                expected_chunk_hash=c_hash,
                snapshot_checksum=snapshot.content_checksum,
                expected_provider=pid,
                expected_model=effective_model,
                expected_schema_version=SCHEMA_VERSION,
                expected_prompt_version=PROMPT_VERSION,
            )
            if is_valid:
                genuinely_completed_chunk_indices.add(c["chunk_index"])

    completed_chunks_count = len(genuinely_completed_chunk_indices)
    pending_chunks_count = len(chunks) - completed_chunks_count

    if completed_chunks_count < len(chunks):
        if overall_status == "SUCCESS":
            overall_status = "INCOMPLETE"
            diag_msgs.append(f"Incomplete analysis: {completed_chunks_count}/{len(chunks)} chunks completed ({pending_chunks_count} pending).")

    # Calculate actual pages covered by completed chunks (ONLY genuinely completed chunks!)
    covered_urls = set()
    completed_ev_ids: List[str] = []
    for c in chunks:
        if c["chunk_index"] in genuinely_completed_chunk_indices:
            covered_urls.update(c.get("urls", []))
            for eid in (c.get("evidence_ids") or []):
                if eid and eid not in completed_ev_ids:
                    completed_ev_ids.append(eid)
    if not completed_ev_ids and covered_urls:
        for p in eligible_pages:
            if (p.resolved_url in covered_urls or p.requested_url in covered_urls) and getattr(p, "evidence_id", None):
                if p.evidence_id not in completed_ev_ids:
                    completed_ev_ids.append(p.evidence_id)
    covered_pages_count = sum(1 for p in eligible_pages if (p.resolved_url in covered_urls or p.requested_url in covered_urls))
    coverage_pct = round((covered_pages_count / len(eligible_pages) * 100.0), 1) if eligible_pages else 0.0

    # Update research_plans with ONLY genuinely completed evidence IDs (DTA-08)
    try:
        updated_analyzed_ids = list(dict.fromkeys(prior_analyzed_ids + completed_ev_ids))
        store.save_research_plan(
            plan_id=active_plan_id,
            plan_version=INCREMENTAL_PLAN_VERSION,
            candidate_id=candidate_id,
            cycle_id=cycle.cycle_id,
            snapshot_id=snapshot.snapshot_id,
            snapshot_checksum=snapshot.content_checksum,
            stage=eff_stage,
            research_mode=eff_rmode,
            target_fields=eff_target_fields,
            initial_evidence_ids=(
                current_ev_ids if eff_stage == "INITIAL" else list((prior_plan or {}).get("initial_evidence_ids") or [])
            ),
            supplementary_evidence_ids=(
                current_ev_ids if eff_stage == "SUPPLEMENTARY" else list((prior_plan or {}).get("supplementary_evidence_ids") or [])
            ),
            analyzed_evidence_ids=updated_analyzed_ids,
            selection_plan_fingerprint=sel_fp,
            provider=pid,
            model=effective_model,
            transport=chunk_plan.get("transport"),
            pricing_version=chunk_plan.get("pricing_version"),
            knowledge_provenance=kb_prov_tag.strip() or None,
            status="COMPLETED" if overall_status == "SUCCESS" else overall_status,
        )
    except Exception:
        pass

    # Calculate actual cost using authoritative pricing config
    actual_cost = calculate_cost(
        input_tokens=total_input_tokens,
        output_tokens=total_output_tokens,
        provider=pid,
        model=effective_model,
    )

    analyzed_page_count = covered_pages_count if overall_status == "SUCCESS" else covered_pages_count

    summary_diag = (
        f"Planned {len(chunks)} chunk(s) across {len(eligible_pages)} eligible pages. "
        f"Completed: {completed_chunks_count}/{len(chunks)} chunks (resumed {resumed_chunks_count}, pending {pending_chunks_count}). "
        f"Coverage: {covered_pages_count}/{len(eligible_pages)} pages ({coverage_pct}%). "
        f"Omitted: {len(omitted_reasons)} pages. Status: {overall_status}."
        f"{kb_prov_tag}"
    )
    if diag_msgs:
        summary_diag += " Diagnostics: " + "; ".join(diag_msgs)

    final_budget_status = budget_store.get_cycle_status(
        cycle.cycle_id,
        stricter_cap_micro_usd=stricter_cap_micro,
        estimated_next_attempt_micro_usd=last_est_chunk_micro,
    )
    if budget_exhaustion_reason:
        final_budget_status["budget_exhaustion_reason"] = budget_exhaustion_reason
    if uncertain_blocked_reason:
        final_budget_status["uncertain_replay_blocked_reason"] = uncertain_blocked_reason

    rec = CompanyAnalysisRecord(
        analysis_id=analysis_id,
        candidate_id=candidate_id,
        snapshot_id=snapshot.snapshot_id,
        provider=pid,
        model=effective_model,
        created_at=now_iso,
        status=overall_status,
        proposed_fields=final_fields,
        raw_response_text="\n---\n".join(raw_responses),
        input_tokens=total_input_tokens,
        output_tokens=total_output_tokens,
        cost_estimate=actual_cost,
        diagnostic_info=summary_diag,
        analyzed_pages_count=analyzed_page_count,
        chunks_count=len(chunks),
        omitted_pages_count=len(omitted_reasons),
        provider_calls_count=physical_attempts_total,
        omitted_pages_reasons=omitted_reasons,
        cycle_id=cycle.cycle_id,
        budget_level=cycle.budget_level,
        authorized_cap_micro_usd=cycle.authorized_cap_micro_usd,
        budget_status=final_budget_status,
        research_commit_id=f"rc_{analysis_id}",
        plan_id=active_plan_id,
        batch_stage=eff_stage,
        research_mode=eff_rmode,
        transport=chunk_plan.get("transport"),
        operator_id=operator_id,
        selection_plan_fingerprint=sel_fp,
        request_fingerprint=first_req_fp,
        knowledge_version=kb_prov_tag.strip() or None,
        vocabulary_version=plan_record.get("vocabulary_version") if isinstance(plan_record, dict) else None,
        pricing_version=chunk_plan.get("pricing_version"),
        snapshot_checksum=snapshot.content_checksum,
        requested_fields=list(eff_target_fields),
        planned_evidence_ids=planned_evidence_ids,
        dispatched_evidence_ids=dispatched_evidence_ids,
        dispatched_urls=dispatched_urls,
        selected_not_dispatched_ids=[eid for eid in current_ev_ids if eid not in set(dispatched_evidence_ids)],
    )
    store.save_analysis_record(rec)

    # Persist immutable provider-specific field proposals (PHASE-02M-05; never auto-approves)
    if aggregated_proposals and hasattr(store, "save_provider_field_proposals"):
        url_sha_map: Dict[str, str] = {}
        snap_urls: Set[str] = set()
        for p_ev in (getattr(snapshot, "pages", None) or []):
            for u_attr in (getattr(p_ev, "resolved_url", None), getattr(p_ev, "requested_url", None)):
                if u_attr:
                    snap_urls.add(u_attr)
                    url_sha_map[u_attr] = getattr(p_ev, "body_content_sha256", None) or getattr(p_ev, "content_sha256", "") or ""
        fields_to_record = set(eff_target_fields) if eff_rmode in ("SELECTED_FIELDS", "CROSS_VERIFICATION", "MISSING_FIELDS") else set(RESEARCH_13_FIELDS)
        pfp_rows: List[Dict[str, Any]] = []
        for fn, fmeta in aggregated_proposals.items():
            if fn not in fields_to_record or not isinstance(fmeta, dict):
                continue
            val_str = str(fmeta.get("value") or "").strip()
            src_u = str(fmeta.get("source_url") or "").strip()
            exc_str = str(fmeta.get("evidence_excerpt") or "").strip()
            is_q = bool(fmeta.get("quarantined"))
            conf_f = float(fmeta.get("confidence") or 0.0)
            ev_strength = "NONE" if is_q or not val_str or val_str == "Not Found" else ("STRONG" if (exc_str and src_u and conf_f >= 0.75) else "MODERATE")
            ver_out = None
            if eff_rmode == "CROSS_VERIFICATION":
                existing_claim = (claims_to_verify or {}).get(fn) or (getattr(reg_record, fn, None) if reg_record is not None else None)
                ver_res = evaluate_cross_verification_outcome(
                    field_name=fn,
                    existing_claim=existing_claim,
                    model_proposal=fmeta,
                    snapshot_urls=snap_urls if snap_urls else None,
                )
                ver_out = ver_res["outcome"]
            pfp_rows.append({
                "candidate_id": candidate_id,
                "snapshot_id": snapshot.snapshot_id,
                "analysis_id": analysis_id,
                "field_name": fn,
                "proposed_value": val_str,
                "provider": pid,
                "model": effective_model,
                "transport": str(chunk_plan.get("transport") or "auto"),
                "source_url": src_u,
                "evidence_excerpt": exc_str,
                "source_content_sha256": url_sha_map.get(src_u, ""),
                "evidence_strength": ev_strength,
                "task_mode": eff_rmode,
                "validation_status": "QUARANTINED" if is_q else ("CONTRADICTED" if ver_out == "CONTRADICTED" else "VALID"),
                "verification_outcome": ver_out,
                "created_at": now_iso,
            })
        if pfp_rows:
            store.save_provider_field_proposals(pfp_rows)

    # PHASE-02D-02B: Trigger deterministic qualification after eligible completed research
    # without altering operator approvals or outreach status (zero LLM calls).
    if rec.status == "SUCCESS" and hasattr(store, "save_qualification_assessment") and reg_record is not None:
        try:
            from sales_engine.research.company_qualification import assess_company_qualification
            import hashlib as _hl
            ass = assess_company_qualification(
                candidate_id=candidate_id,
                canonical_domain=snapshot.canonical_domain,
                company_name=snapshot.company_name,
                pages=eligible_pages,
                reg_record=reg_record,
                field_reviews=field_reviews,
                provider_proposals=store.list_provider_field_proposals(candidate_id, snapshot.snapshot_id) if hasattr(store, "list_provider_field_proposals") else [],
                knowledge_session=knowledge_session,
            )
            ass_d = ass.to_dict()
            ev_fp = _hl.sha256(f"{snapshot.snapshot_id}:{snapshot.content_checksum}:{rec.analysis_id}".encode("utf-8")).hexdigest()[:32]
            store.save_qualification_assessment(
                candidate_id=candidate_id,
                snapshot_id=snapshot.snapshot_id,
                snapshot_checksum=snapshot.content_checksum,
                canonical_domain=snapshot.canonical_domain,
                evidence_fingerprint=ev_fp,
                knowledge_version=(ass.knowledge_provenance or {}).get("snapshot_id") or "default",
                strategy_version="default",
                vocabulary_version=ass.vocabulary_version,
                assessment_dict=ass_d,
                evaluated_by=operator_id,
            )
        except Exception:
            pass

    return rec


def estimate_analysis_preflight(
    snapshot: ResearchSnapshot,
    provider_id: str = "gemini",
    model: Optional[str] = None,
    chunk_size_chars: int = 40_000,
    knowledge_session: Optional[Any] = None,
    approved_fields: Optional[Dict[str, Any]] = None,
    overrides: Optional[Any] = None,
    transport: Optional[str] = None,
    research_mode: str = "MISSING_FIELDS",
    selected_fields: Optional[List[str]] = None,
    completed_evidence_ids: Optional[Sequence[str]] = None,
    available_budget_micro_usd: Optional[int] = None,
) -> Dict[str, Any]:
    """
    P1-B / PHASE-02C-01 / PHASE-02M-04 / STAB-05C-FIN: Calculates official pre-inference token and cost
    estimates using the single authoritative provider-specific pricing & request estimator.
    Distinguishes full-selection advisory cost from actual remaining-plan & next-pending-chunk cost.
    Unknown pricing is NEVER masked as Gemini pricing or $0.00.
    """
    from sales_engine.llm_gateway.provider_governance import compute_provider_request_estimate_micro_usd
    from sales_engine.research.pricing_config import get_strict_model_pricing
    from sales_engine.research.research_budget import micro_to_usd

    pid = (provider_id or "gemini").lower()
    target_model = model or (DEFAULT_GEMINI_MODEL if pid == "gemini" else "default")
    pricing = get_strict_model_pricing(pid, target_model)

    selected_pages, omitted, selection_meta = select_pages_for_analysis(
        snapshot,
        knowledge_session=knowledge_session,
        approved_fields=approved_fields,
        overrides=overrides,
    )
    chunks, eligible_pages, _ = partition_snapshot_into_chunks(
        snapshot,
        chunk_size_chars=chunk_size_chars,
        use_page_selection=True,
        knowledge_session=knowledge_session,
        approved_fields=approved_fields,
        overrides=overrides,
        preselected_pages=selected_pages,
        preselected_omitted=omitted,
    )
    total_chars = sum(len(c["text"]) for c in chunks)

    completed_ev_set = {str(x).strip() for x in (completed_evidence_ids or []) if str(x).strip()}
    eff_rmode = (research_mode or "MISSING_FIELDS").upper()

    schema_chars = len(json.dumps(LEAD_REGISTER_13_FIELDS_SCHEMA, separators=(",", ":")))
    estimated_input_tokens = 0
    estimated_output_tokens = 0
    total_micro_usd = 0
    remaining_micro_usd = 0
    next_attempt_micro_usd: Optional[int] = None
    next_attempt_serialized_chars: int = 0
    pending_chunks_count = 0
    completed_compatible_chunks_count = 0
    pricing_known = pricing is not None

    for idx, c in enumerate(chunks):
        c_ev = [str(x).strip() for x in (c.get("evidence_ids") or []) if str(x).strip()]
        chunk_already_done = (
            eff_rmode != "CROSS_CHECK"
            and bool(c_ev)
            and bool(completed_ev_set)
            and set(c_ev).issubset(completed_ev_set)
        )
        ser_chars = len(c["text"]) + 1250 + schema_chars
        estimated_input_tokens += math.ceil(ser_chars / 4.0) + 250
        estimated_output_tokens += 2500
        if chunk_already_done:
            completed_compatible_chunks_count += 1
        else:
            pending_chunks_count += 1
        if pricing_known:
            c_micro, _, _ = compute_provider_request_estimate_micro_usd(
                provider_id=pid,
                model_id=target_model,
                serialized_input_chars=ser_chars,
                max_output_tokens=2500,
            )
            if c_micro is None:
                pricing_known = False
            else:
                total_micro_usd += c_micro
                if not chunk_already_done:
                    remaining_micro_usd += c_micro
                    if next_attempt_micro_usd is None:
                        next_attempt_micro_usd = c_micro
                        next_attempt_serialized_chars = ser_chars

    # If all chunks are already completed, fall back next_attempt to 0 (no pending dispatch)
    if pricing_known and pending_chunks_count == 0 and chunks:
        next_attempt_micro_usd = 0
        next_attempt_serialized_chars = 0

    completed_compatible_pages_count = sum(
        1 for p in eligible_pages if getattr(p, "evidence_id", None) in completed_ev_set
    ) if eff_rmode != "CROSS_CHECK" else 0
    pending_pages_count = max(0, len(eligible_pages) - completed_compatible_pages_count)

    estimated_cost = micro_to_usd(total_micro_usd) if pricing_known else None
    estimated_remaining_plan_usd = micro_to_usd(remaining_micro_usd) if pricing_known else None
    estimated_next_attempt_usd = micro_to_usd(next_attempt_micro_usd) if (pricing_known and next_attempt_micro_usd is not None) else None

    # Compute maximum authorized retry exposure on remaining pending chunks (STAB-05B-R / STAB-05C-FIN)
    max_attempts_per_chunk = 1
    if pid == "gemini":
        try:
            from sales_engine.llm_gateway.gemini_reliability import resolve_gemini_retry_policy
            max_attempts_per_chunk = int(resolve_gemini_retry_policy().max_attempts)
        except Exception:
            max_attempts_per_chunk = 2
    eff_plan_micro = remaining_micro_usd if completed_compatible_chunks_count > 0 else total_micro_usd
    max_retry_exposure_micro = (eff_plan_micro * max_attempts_per_chunk) if pricing_known else None
    estimated_max_retry_exposure_usd = micro_to_usd(max_retry_exposure_micro) if max_retry_exposure_micro is not None else None

    recommended_additional_auth_micro: Optional[int] = None
    recommended_additional_auth_usd: Optional[float] = None
    if pricing_known and available_budget_micro_usd is not None:
        recommended_additional_auth_micro = max(0, eff_plan_micro - int(available_budget_micro_usd))
        recommended_additional_auth_usd = micro_to_usd(recommended_additional_auth_micro)

    planned_chunks_count = len(chunks)
    capped_chunks_count = min(planned_chunks_count, 5)  # MAX_ALLOWED_CHUNKS = 5
    will_omit_chunks = planned_chunks_count > capped_chunks_count
    actual_body_chars = int(selection_meta.get("selected_chars", 0))
    eq_summary = dict(selection_meta.get("extraction_quality_summary") or {})
    eq_summary["serialized_prompt_chars"] = total_chars
    eq_summary["actual_body_chars"] = actual_body_chars
    selection_meta["extraction_quality_summary"] = eq_summary

    return {
        "provider": pid,
        "model": target_model,
        "transport": transport or "auto",
        "research_mode": eff_rmode,
        "selected_fields": list(selected_fields or []),
        "eligible_pages_count": len(eligible_pages),
        "completed_compatible_pages_count": completed_compatible_pages_count,
        "pending_pages_count": pending_pages_count,
        "omitted_pages_count": len(omitted),
        "chunks_count": planned_chunks_count,
        "completed_compatible_chunks_count": completed_compatible_chunks_count,
        "pending_chunks_count": pending_chunks_count,
        "capped_chunks_count": capped_chunks_count,
        "will_omit_chunks": will_omit_chunks,
        "omitted_chunks_count": max(0, planned_chunks_count - capped_chunks_count),
        "total_context_chars": total_chars,
        "next_attempt_serialized_chars": next_attempt_serialized_chars,
        "actual_body_chars": actual_body_chars,
        "serialized_prompt_chars": total_chars,
        "has_usable_content": len(eligible_pages) > 0,
        "extraction_quality_summary": eq_summary,
        "estimated_input_tokens": estimated_input_tokens,
        "estimated_output_tokens": estimated_output_tokens,
        "pricing_known": pricing_known,
        "estimated_cost_micro_usd": total_micro_usd if pricing_known else None,
        "estimated_cost_usd": estimated_cost,
        "estimated_selected_evidence_usd": estimated_cost,
        "estimated_full_plan_micro_usd": total_micro_usd if pricing_known else None,
        "estimated_full_plan_usd": estimated_cost,
        "estimated_remaining_plan_micro_usd": remaining_micro_usd if pricing_known else None,
        "estimated_remaining_plan_usd": estimated_remaining_plan_usd,
        "estimated_next_attempt_micro_usd": next_attempt_micro_usd if pricing_known else None,
        "estimated_next_attempt_usd": estimated_next_attempt_usd,
        "max_attempts_per_chunk": max_attempts_per_chunk,
        "estimated_max_retry_exposure_micro_usd": max_retry_exposure_micro,
        "estimated_max_retry_exposure_usd": estimated_max_retry_exposure_usd,
        "recommended_additional_auth_micro_usd": recommended_additional_auth_micro,
        "recommended_additional_auth_usd": recommended_additional_auth_usd,
        "hypothetical_commercial_cost_usd": estimated_cost,
        "pricing_catalog_tier": pricing.billing_tier if pricing else "UNKNOWN",
        "billing_tier": "Not verified",
        "pricing_version": pricing.pricing_version if pricing else "UNKNOWN",
        "pricing_source_date": pricing.source_date if pricing else "UNKNOWN",
        "rate_input_1m": pricing.input_usd_per_1m if pricing else None,
        "rate_output_1m": pricing.output_usd_per_1m if pricing else None,
        "selection_metadata": selection_meta,
    }


def classify_financial_eligibility(
    *,
    pricing_known: bool,
    provider_admitted: bool,
    provider_block_reason: Optional[str] = None,
    available_budget_micro_usd: Optional[int] = None,
    next_attempt_micro_usd: Optional[int] = None,
    full_plan_micro_usd: Optional[int] = None,
    budget_exhaustion_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """
    STAB-05B-R Section 6: Distinguish chunk-level next-attempt eligibility from
    full-plan affordability without ever presenting chunk-1 eligibility as
    guaranteed full-plan affordability.

    Returns dict with `eligibility_status` in:
      FULL_PLAN_AFFORDABLE | NEXT_ATTEMPT_ELIGIBLE | FULL_PLAN_NOT_AFFORDABLE |
      BLOCKED_BUDGET | BLOCKED_PROVIDER | UNKNOWN
    """
    if not pricing_known or available_budget_micro_usd is None or next_attempt_micro_usd is None:
        return {
            "eligibility_status": "UNKNOWN",
            "reason": "Pricing or budget state is UNKNOWN; live dispatch requires verified pricing and authorization.",
        }
    if not provider_admitted:
        rsn = (provider_block_reason or "").upper()
        if "BUDGET" in rsn or "CEILING" in rsn:
            return {
                "eligibility_status": "BLOCKED_BUDGET",
                "reason": provider_block_reason or "Blocked by financial budget ceiling.",
            }
        return {
            "eligibility_status": "BLOCKED_PROVIDER",
            "reason": provider_block_reason or "Provider admission blocked.",
        }
    if budget_exhaustion_reason:
        return {
            "eligibility_status": "BLOCKED_BUDGET",
            "reason": f"Blocked by budget policy ({budget_exhaustion_reason}).",
        }
    if next_attempt_micro_usd > available_budget_micro_usd:
        return {
            "eligibility_status": "BLOCKED_BUDGET",
            "reason": (
                f"Next physical attempt (${next_attempt_micro_usd / 1_000_000.0:.6f}) exceeds "
                f"remaining company budget (${available_budget_micro_usd / 1_000_000.0:.6f})."
            ),
        }
    fp_micro = full_plan_micro_usd if full_plan_micro_usd is not None else next_attempt_micro_usd
    if fp_micro <= available_budget_micro_usd:
        return {
            "eligibility_status": "FULL_PLAN_AFFORDABLE",
            "reason": (
                f"Full selected analysis plan (${fp_micro / 1_000_000.0:.6f}) fits within "
                f"remaining budget (${available_budget_micro_usd / 1_000_000.0:.6f})."
            ),
        }
    return {
        "eligibility_status": "NEXT_ATTEMPT_ELIGIBLE",
        "full_plan_status": "FULL_PLAN_NOT_AFFORDABLE",
        "reason": (
            f"Chunk 1 (${next_attempt_micro_usd / 1_000_000.0:.6f}) is eligible, but full selected plan "
            f"(${fp_micro / 1_000_000.0:.6f}) exceeds remaining budget (${available_budget_micro_usd / 1_000_000.0:.6f})."
        ),
    }
