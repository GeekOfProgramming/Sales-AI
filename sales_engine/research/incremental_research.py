"""
sales_engine/research/incremental_research.py
PHASE-02D-01: Incremental Budget-Aware Research Plan (20+20 ceilings, max 40),
Evidence-Supported Field Coverage & Stopping Rules, Supplementary Page Recommender,
and Provider-Aware Bounded Chunk Planner.

Reuses intelligent_page_selector.py, provider_governance.py, pricing_config.py,
and six_provider_registry.py. Zero parallel pipelines, zero live API calls.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sales_engine.llm_gateway.provider_governance import (
    compute_provider_request_estimate_micro_usd,
)
from sales_engine.llm_gateway.six_provider_registry import (
    MODEL_CAPABILITY_CATALOG,
    ProviderTransport,
)
from sales_engine.research.intelligent_page_selector import (
    RESEARCH_13_FIELDS,
    SelectionOverrideContract,
    run_intelligent_page_selection,
)
from sales_engine.research.pricing_config import get_strict_model_pricing


INITIAL_MAX_PAGES = 20
SUPPLEMENTARY_MAX_PAGES = 20
INCREMENTAL_MAX_TOTAL_PAGES = 40
INCREMENTAL_PLAN_VERSION = "2026-12-12.02d01.v1"

CORE_REQUIRED_FIELDS: Tuple[str, ...] = (
    "company_name",
    "official_website",
    "business_activities",
)


# ---------------------------------------------------------------------------
# 1. Evidence-Supported Field Coverage & Stopping Rules (Mission 4)
# ---------------------------------------------------------------------------

def compute_actual_field_coverage(
    *,
    reg_record: Optional[Any] = None,
    field_reviews: Optional[Dict[str, Any]] = None,
    analysis_record: Optional[Any] = None,
    selection_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Distinguishes:
    - OPERATOR_APPROVED
    - EXPLICIT_EXTRACTED_FACT
    - BODY_SUPPORTED_POTENTIAL
    - URL_TITLE_POTENTIAL
    - CONTRADICTORY_EVIDENCE
    - UNSUPPORTED_AI_CLAIM
    - MISSING_EVIDENCE
    Never treats predicted page coverage as completed research.
    """
    reviews = field_reviews or {}
    proposed = (getattr(analysis_record, "proposed_fields", None) or {}) if analysis_record else {}
    sel_tiers = ((selection_meta or {}).get("field_evidence_tiers") or {})
    contradictions = set((selection_meta or {}).get("contradictory_fields") or [])

    fields_out: Dict[str, Dict[str, Any]] = {}
    sufficient_fields: List[str] = []
    missing_or_weak_fields: List[str] = []
    approved_count = 0
    extracted_count = 0

    for fn in RESEARCH_13_FIELDS:
        rev = reviews.get(fn)
        prop = proposed.get(fn) if isinstance(proposed.get(fn), dict) else None
        reg_val = getattr(reg_record, fn, None) if reg_record is not None else None

        if rev is not None and getattr(rev, "review_state", "") in ("OPERATOR_APPROVED", "OPERATOR_CORRECTED"):
            status = "OPERATOR_APPROVED"
            is_suff = True
            approved_count += 1
            sufficient_fields.append(fn)
            val_display = getattr(rev, "approved_value", None) or reg_val
            src_url = getattr(rev, "evidence_url", None)
        elif fn in contradictions:
            status = "CONTRADICTORY_EVIDENCE"
            is_suff = False
            missing_or_weak_fields.append(fn)
            val_display = reg_val
            src_url = None
        elif prop is not None and prop.get("quarantined"):
            status = "UNSUPPORTED_AI_CLAIM"
            is_suff = False
            missing_or_weak_fields.append(fn)
            val_display = None
            src_url = prop.get("source_url")
        elif (
            prop is not None
            and prop.get("value")
            and str(prop.get("value")).strip() not in ("", "Not Found", "None", "null")
            and (prop.get("evidence_excerpt") or prop.get("source_url"))
        ):
            status = "EXPLICIT_EXTRACTED_FACT"
            is_suff = True
            extracted_count += 1
            sufficient_fields.append(fn)
            val_display = prop.get("value")
            src_url = prop.get("source_url")
        elif sel_tiers.get(fn) in ("EXPLICIT_FACT", "BODY_POTENTIAL"):
            status = "BODY_SUPPORTED_POTENTIAL"
            is_suff = False
            missing_or_weak_fields.append(fn)
            val_display = None
            src_url = None
        elif sel_tiers.get(fn) == "URL_TITLE_POTENTIAL":
            status = "URL_TITLE_POTENTIAL"
            is_suff = False
            missing_or_weak_fields.append(fn)
            val_display = None
            src_url = None
        else:
            status = "MISSING_EVIDENCE"
            is_suff = False
            missing_or_weak_fields.append(fn)
            val_display = None
            src_url = None

        fields_out[fn] = {
            "field_name": fn,
            "status": status,
            "is_sufficient": is_suff,
            "value": val_display,
            "source_url": src_url,
        }

    return {
        "fields": fields_out,
        "sufficient_fields": sufficient_fields,
        "missing_or_weak_fields": missing_or_weak_fields,
        "approved_fields_count": approved_count,
        "extracted_facts_count": extracted_count,
        "sufficient_count": len(sufficient_fields),
        "missing_count": len(missing_or_weak_fields),
        "total_fields": len(RESEARCH_13_FIELDS),
    }


def evaluate_stopping_rule(
    *,
    research_mode: str,
    coverage_summary: Dict[str, Any],
    target_fields: Optional[Sequence[str]] = None,
) -> Tuple[bool, str]:
    """
    Determine whether the authorized research task already has sufficient evidence
    and should stop without dispatching additional chunks/batches.
    """
    rmode = (research_mode or "FULL_RESEARCH").strip().upper()
    fields_map = coverage_summary.get("fields") or {}
    targets = list(target_fields) if target_fields else list(RESEARCH_13_FIELDS)

    if rmode == "MISSING_FIELDS":
        remaining = [f for f in targets if not (fields_map.get(f) or {}).get("is_sufficient")]
        if not remaining:
            return True, "All target missing fields already have sufficient evidence or operator approval."
        return False, f"{len(remaining)} missing/weak field(s) remain: {', '.join(remaining[:5])}."

    # FULL_RESEARCH: stop if all 13 fields are already sufficient
    remaining_all = [f for f in RESEARCH_13_FIELDS if not (fields_map.get(f) or {}).get("is_sufficient")]
    if not remaining_all:
        return True, "All 13 fields have sufficient evidence or operator approval."
    return False, f"{len(remaining_all)} field(s) remain unverified/missing."


# ---------------------------------------------------------------------------
# 2. Supplementary Page Recommender (Mission 5)
# ---------------------------------------------------------------------------

def _canonical_url_identity(url: Optional[str]) -> str:
    """Canonical URL identity collapsing scheme/www/trailing-slash aliases for dedup checks."""
    raw = (url or "").strip().lower()
    if not raw:
        return ""
    import urllib.parse as _up
    p = _up.urlsplit(raw)
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = (p.path or "/").rstrip("/") or "/"
    return f"{host}{path}" + (f"?{p.query}" if p.query else "")


def _page_content_identity(page: Any) -> str:
    """Stable content fingerprint for cross-stage deduplication."""
    bsha = (getattr(page, "body_content_sha256", None) or "").strip()
    if bsha and bsha != "0" * 64:
        return bsha
    csha = (getattr(page, "content_sha256", None) or "").strip()
    if csha and csha != "0" * 64:
        return csha
    body = (getattr(page, "cleaned_text", None) or "").strip()
    if body:
        return hashlib.sha256(body.encode("utf-8")).hexdigest()
    return ""


def recommend_supplementary_pages(
    snapshot: Any,
    *,
    already_selected_ids: Sequence[str],
    missing_fields: Optional[Sequence[str]] = None,
    knowledge_session: Optional[Any] = None,
    approved_fields: Optional[Dict[str, Any]] = None,
    max_additional_pages: int = SUPPLEMENTARY_MAX_PAGES,
    max_total_pages: int = INCREMENTAL_MAX_TOTAL_PAGES,
    provider_id: str = "gemini",
    model: Optional[str] = None,
    has_initial_successful_analysis: bool = False,
) -> Dict[str, Any]:
    """
    Recommends up to 20 additional source pages (capped at 40 total across the plan)
    from remaining eligible snapshot pages without recrawling or auto-dispatching.

    STAB-05B-R invariants:
    - Evaluates the complete active evidence inventory.
    - Excludes pages already in `already_selected_ids` by evidence_id, content hash
      (body_content_sha256 / content_sha256), AND canonical www/non-www URL identity.
    - Clearly distinguishes PROVISIONAL_RECOMMENDATIONS (before any initial successful
      analysis exists) from POST_ANALYSIS_RECOMMENDATIONS (after initial success).
    """
    rec_basis = (
        "POST_ANALYSIS_RECOMMENDATIONS"
        if has_initial_successful_analysis
        else "PROVISIONAL_RECOMMENDATIONS"
    )
    already_set = {str(eid) for eid in (already_selected_ids or []) if eid}
    remaining_cap = max(0, min(int(max_additional_pages), int(max_total_pages) - len(already_set)))
    if remaining_cap == 0:
        return {
            "recommended_pages": [],
            "recommended_evidence_ids": [],
            "no_useful_additional_evidence": True,
            "recommendation_basis": rec_basis,
            "excluded_duplicate_count": 0,
            "reason": f"Incremental plan cap reached ({len(already_set)}/{max_total_pages} pages already selected).",
            "remaining_cap": 0,
            "estimated_cost_usd": None,
            "pricing_known": False,
        }

    # Build content-identity and canonical-URL sets from already selected/analyzed pages
    all_snap_pages = list(getattr(snapshot, "pages", None) or [])
    already_hashes: Set[str] = set()
    already_canon_urls: Set[str] = set()
    for p in all_snap_pages:
        if str(getattr(p, "evidence_id", "")) in already_set:
            ch = _page_content_identity(p)
            if ch:
                already_hashes.add(ch)
            cu = _canonical_url_identity(getattr(p, "resolved_url", None) or getattr(p, "requested_url", None))
            if cu:
                already_canon_urls.add(cu)

    # Build a filtered view of snapshot.pages excluding already_selected_ids AND duplicate content/aliases
    class _FilteredSnap:
        pass

    fs = _FilteredSnap()
    fs.snapshot_id = getattr(snapshot, "snapshot_id", "")
    fs.candidate_id = getattr(snapshot, "candidate_id", "")
    fs.canonical_domain = getattr(snapshot, "canonical_domain", "")
    fs.company_name = getattr(snapshot, "company_name", "")
    fs.content_checksum = getattr(snapshot, "content_checksum", "")
    remaining_non_dup_pages = []
    excluded_dup_count = 0
    for p in all_snap_pages:
        eid = str(getattr(p, "evidence_id", ""))
        if eid in already_set:
            continue
        ch = _page_content_identity(p)
        cu = _canonical_url_identity(getattr(p, "resolved_url", None) or getattr(p, "requested_url", None))
        if (ch and ch in already_hashes) or (cu and cu in already_canon_urls):
            excluded_dup_count += 1
            continue
        remaining_non_dup_pages.append(p)
    fs.pages = remaining_non_dup_pages

    if not fs.pages:
        return {
            "recommended_pages": [],
            "recommended_evidence_ids": [],
            "no_useful_additional_evidence": True,
            "recommendation_basis": rec_basis,
            "excluded_duplicate_count": excluded_dup_count,
            "reason": (
                f"No remaining unique unanalyzed pages exist in the saved snapshot "
                f"({excluded_dup_count} duplicate page(s) excluded)."
                if excluded_dup_count > 0
                else "No remaining unanalyzed pages exist in the saved snapshot."
            ),
            "remaining_cap": remaining_cap,
            "estimated_cost_usd": None,
            "pricing_known": False,
        }

    # Treat already-covered fields as approved_set for marginal-value prioritization
    covered_hint = dict(approved_fields or {})
    if missing_fields is not None:
        missing_set = set(missing_fields)
        for fn in RESEARCH_13_FIELDS:
            if fn not in missing_set and fn not in covered_hint:
                covered_hint[fn] = True

    rec_pages, rec_omitted, rec_meta = run_intelligent_page_selection(
        fs,
        max_total_pages=remaining_cap,
        knowledge_session=knowledge_session,
        approved_fields=covered_hint,
    )
    rec_ids = [str(getattr(p, "evidence_id", "")) for p in rec_pages if getattr(p, "evidence_id", None)]

    # Check if recommended pages actually have meaningful marginal value
    if not rec_pages:
        return {
            "recommended_pages": [],
            "recommended_evidence_ids": [],
            "no_useful_additional_evidence": True,
            "recommendation_basis": rec_basis,
            "excluded_duplicate_count": excluded_dup_count,
            "reason": "No useful additional evidence found among remaining snapshot pages (all redundant or low-quality).",
            "remaining_cap": remaining_cap,
            "omitted_reasons": rec_omitted,
            "estimated_cost_usd": None,
            "pricing_known": False,
        }

    total_chars = sum(len((getattr(p, "cleaned_text", None) or "")) for p in rec_pages)
    pid = (provider_id or "gemini").strip().lower()
    tgt_model = model or "gemini-3.5-flash-lite"
    strict_p = get_strict_model_pricing(pid, tgt_model)
    est_usd: Optional[float] = None
    pricing_known = strict_p is not None
    if pricing_known:
        c_micro, _, _ = compute_provider_request_estimate_micro_usd(
            provider_id=pid,
            model_id=tgt_model,
            serialized_input_chars=total_chars + 3500,
            max_output_tokens=2500,
        )
        if c_micro is not None:
            est_usd = round(c_micro / 1_000_000.0, 6)
        else:
            pricing_known = False

    return {
        "recommended_pages": rec_pages,
        "recommended_evidence_ids": rec_ids,
        "recommended_preview": rec_meta.get("selected_pages_preview") or [],
        "no_useful_additional_evidence": False,
        "recommendation_basis": rec_basis,
        "excluded_duplicate_count": excluded_dup_count,
        "reason": (
            f"Recommended {len(rec_pages)} supplementary page(s) targeting missing evidence (cap {remaining_cap})."
            if has_initial_successful_analysis
            else f"Provisional: {len(rec_pages)} additional non-duplicate page(s) available (run initial analysis first for post-analysis gap targeting)."
        ),
        "remaining_cap": remaining_cap,
        "total_chars": total_chars,
        "estimated_cost_usd": est_usd,
        "pricing_known": pricing_known,
        "selection_metadata": rec_meta,
    }


# ---------------------------------------------------------------------------
# 3. Provider-Aware Bounded Chunk Planner (Mission 6)
# ---------------------------------------------------------------------------

def plan_provider_aware_chunks(
    pages: Sequence[Any],
    *,
    provider_id: str,
    model_id: str,
    system_prompt: str,
    response_schema: Dict[str, Any],
    research_mode: str = "FULL_RESEARCH",
    target_fields: Optional[Sequence[str]] = None,
    transport: Optional[str] = None,
    default_chunk_chars: int = 40_000,
    global_max_request_micro_usd: int = 100_000,
) -> Dict[str, Any]:
    """
    Plans bounded chunks respecting provider context_window, output token reserve,
    serialized overhead (system prompt + task instructions + schema), and $0.10/req cap.
    Never silently omits facts or changes model/transport; fails closed with exact
    limiting factor if no valid request fits.
    """
    pid = (provider_id or "gemini").strip().lower()
    spec = MODEL_CAPABILITY_CATALOG.get(f"{pid}:{model_id}") or MODEL_CAPABILITY_CATALOG.get(model_id)
    strict_pricing = get_strict_model_pricing(pid, model_id)

    schema_chars = len(json.dumps(response_schema, separators=(",", ":")))
    task_instr_chars = 350 + (len(",".join(target_fields)) if target_fields else 0)
    overhead_chars = len(system_prompt or "") + schema_chars + task_instr_chars
    max_out_tokens = min(2500, int(spec.max_output_tokens)) if (spec and spec.max_output_tokens) else 2500

    # Derive max input chars from model context_window if known (conservative ~3.5 chars/token)
    if spec and spec.context_window:
        avail_input_tokens = max(0, int(spec.context_window) - max_out_tokens - 512)
        context_char_bound = int(avail_input_tokens * 3.5)
    else:
        context_char_bound = default_chunk_chars

    effective_max_chunk_chars = min(default_chunk_chars, max(0, context_char_bound - overhead_chars))
    if effective_max_chunk_chars < 500:
        return {
            "blocked": True,
            "blocking_factor": (
                f"Context window of '{pid}:{model_id}' ({spec.context_window if spec else 'UNKNOWN'} tokens) "
                f"is too small for serialized system prompt + schema overhead ({overhead_chars} chars)."
            ),
            "chunks": [],
            "pricing_version": strict_pricing.pricing_version if strict_pricing else "UNKNOWN",
        }

    # Check if pricing allows splitting smaller to stay under $0.10/req
    chunks: List[Dict[str, Any]] = []
    cur_blocks: List[str] = []
    cur_urls: List[str] = []
    cur_ev_ids: List[str] = []
    cur_chars = 0

    def _flush() -> Optional[str]:
        nonlocal cur_blocks, cur_urls, cur_ev_ids, cur_chars
        if not cur_blocks:
            return None
        text_joined = "\n\n".join(cur_blocks)
        if strict_pricing is not None:
            est_m, _, _ = compute_provider_request_estimate_micro_usd(
                provider_id=pid,
                model_id=model_id,
                serialized_input_chars=len(text_joined) + overhead_chars,
                max_output_tokens=max_out_tokens,
            )
            if est_m is not None and est_m > global_max_request_micro_usd:
                return (
                    f"Single chunk request (${est_m / 1_000_000.0:.6f}) exceeds global per-request "
                    f"ceiling (${global_max_request_micro_usd / 1_000_000.0:.3f}) for '{pid}:{model_id}'."
                )
        idx = len(chunks) + 1
        chunks.append({
            "chunk_index": idx,
            "text": text_joined,
            "urls": list(cur_urls),
            "evidence_ids": list(cur_ev_ids),
            "char_count": len(text_joined),
            "chunk_hash": hashlib.sha256(text_joined.encode("utf-8")).hexdigest()[:16],
        })
        cur_blocks = []
        cur_urls = []
        cur_ev_ids = []
        cur_chars = 0
        return None

    # Deduplicate identical body content in prompt payload while preserving ALL selected source URLs & evidence IDs
    # (STAB-05B-R Section 16: never transmit repeated identical body copies or charge twice for identical pages)
    deduped_payload_entries: List[Dict[str, Any]] = []
    entry_by_body_hash: Dict[str, Dict[str, Any]] = {}
    deduplicated_copies_count = 0
    for p in pages:
        url = getattr(p, "resolved_url", None) or getattr(p, "requested_url", "")
        ev_id = str(getattr(p, "evidence_id", "") or "")
        body = (getattr(p, "cleaned_text", None) or "").strip()
        if not body:
            continue
        bhash = _page_content_identity(p) or hashlib.sha256(body.encode("utf-8")).hexdigest()
        if bhash in entry_by_body_hash:
            existing = entry_by_body_hash[bhash]
            if url and url not in existing["urls"]:
                existing["urls"].append(url)
            if ev_id and ev_id not in existing["evidence_ids"]:
                existing["evidence_ids"].append(ev_id)
            deduplicated_copies_count += 1
            continue
        ent = {
            "url": url,
            "urls": [url] if url else [],
            "evidence_ids": [ev_id] if ev_id else [],
            "title": getattr(p, "title", None) or "No Title",
            "page_type": getattr(p, "page_type", None) or "general",
            "body": body,
        }
        entry_by_body_hash[bhash] = ent
        deduped_payload_entries.append(ent)

    for ent in deduped_payload_entries:
        url = ent["url"]
        alias_suffix = f" | ALIAS URLS: {', '.join(ent['urls'][1:])}" if len(ent["urls"]) > 1 else ""
        block = f"--- PAGE [{ent['page_type'].upper()}] URL: {url}{alias_suffix} | TITLE: {ent['title']} ---\n{ent['body']}\n"

        # If adding this page exceeds effective_max_chunk_chars, flush first
        if cur_blocks and (cur_chars + len(block) > effective_max_chunk_chars):
            err = _flush()
            if err:
                return {"blocked": True, "blocking_factor": err, "chunks": [], "pricing_version": strict_pricing.pricing_version if strict_pricing else "UNKNOWN"}

        # Never truncate/omit a single oversized page silently; bound only if a single page exceeds window
        if len(block) > effective_max_chunk_chars:
            if cur_blocks:
                err = _flush()
                if err:
                    return {"blocked": True, "blocking_factor": err, "chunks": [], "pricing_version": strict_pricing.pricing_version if strict_pricing else "UNKNOWN"}
            return {
                "blocked": True,
                "blocking_factor": (
                    f"Page '{url}' ({len(block)} chars) exceeds provider '{pid}:{model_id}' "
                    f"chunk capacity ({effective_max_chunk_chars} chars); refusing silent fact omission."
                ),
                "chunks": [],
                "pricing_version": strict_pricing.pricing_version if strict_pricing else "UNKNOWN",
            }

        cur_blocks.append(block)
        for u_item in ent["urls"]:
            if u_item not in cur_urls:
                cur_urls.append(u_item)
        for eid_item in ent["evidence_ids"]:
            if eid_item not in cur_ev_ids:
                cur_ev_ids.append(eid_item)
        cur_chars += len(block)

    err = _flush()
    if err:
        return {"blocked": True, "blocking_factor": err, "chunks": [], "pricing_version": strict_pricing.pricing_version if strict_pricing else "UNKNOWN"}

    return {
        "blocked": False,
        "blocking_factor": None,
        "chunks": chunks,
        "effective_max_chunk_chars": effective_max_chunk_chars,
        "max_output_tokens": max_out_tokens,
        "overhead_chars": overhead_chars,
        "pricing_version": strict_pricing.pricing_version if strict_pricing else "UNKNOWN",
        "transport": transport or (spec.transport.value if spec else "unknown"),
        "deduplicated_payload_copies_count": deduplicated_copies_count,
    }


def compute_request_fingerprint(
    *,
    candidate_id: str,
    snapshot_id: str,
    snapshot_checksum: str,
    selection_plan_fingerprint: str,
    evidence_ids: Sequence[str],
    research_mode: str,
    requested_fields: Sequence[str],
    provider: str,
    model: str,
    transport: str,
    schema_version: str,
    prompt_version: str,
    chunk_hash: str,
) -> str:
    payload = {
        "candidate_id": candidate_id,
        "snapshot_id": snapshot_id,
        "snapshot_checksum": snapshot_checksum,
        "selection_plan_fingerprint": selection_plan_fingerprint,
        "evidence_ids": sorted(str(e) for e in evidence_ids),
        "research_mode": research_mode,
        "requested_fields": sorted(str(f) for f in requested_fields),
        "provider": provider,
        "model": model,
        "transport": transport,
        "schema_version": schema_version,
        "prompt_version": prompt_version,
        "chunk_hash": chunk_hash,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
