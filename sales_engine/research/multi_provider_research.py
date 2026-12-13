"""
sales_engine/research/multi_provider_research.py
PHASE-02M-05: Multi-Provider Research Modes (FULL_RESEARCH, MISSING_FIELDS,
SELECTED_FIELDS, CROSS_VERIFICATION), Field-Level Proposal Consolidation,
Identical-Source Deduplication, and Evidence-Grounded Cross-Verification.

Invariants:
- Never auto-promotes model proposals into operator-approved records.
- Never resolves factual conflicts via model voting alone.
- Never counts matching model outputs on identical (source_url, content_sha256)
  as independent source corroboration.
- Never implies external verification when only saved snapshot evidence was used.
- Zero live API calls, zero automatic fallback.
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sales_engine.research.intelligent_page_selector import RESEARCH_13_FIELDS


VALID_RESEARCH_MODES = frozenset({
    "FULL_RESEARCH",
    "MISSING_FIELDS",
    "SELECTED_FIELDS",
    "CROSS_VERIFICATION",
})

CROSS_VERIFICATION_OUTCOMES = frozenset({
    "SUPPORTED",
    "CONTRADICTED",
    "INSUFFICIENT_EVIDENCE",
    "UNVERIFIABLE",
})


def validate_selected_fields(selected_fields: Optional[Sequence[str]]) -> Tuple[bool, List[str], Optional[str]]:
    """Validate exact field IDs against the authoritative 13-field schema."""
    if not selected_fields:
        return False, [], "SELECTED_FIELDS mode requires at least one valid field ID."
    cleaned: List[str] = []
    invalid: List[str] = []
    valid_set = set(RESEARCH_13_FIELDS)
    for raw in selected_fields:
        fn = str(raw or "").strip()
        if not fn:
            continue
        if fn not in valid_set:
            invalid.append(fn)
        elif fn not in cleaned:
            cleaned.append(fn)
    if invalid:
        return False, [], f"Invalid 13-field ID(s): {', '.join(invalid)}."
    if not cleaned:
        return False, [], "SELECTED_FIELDS mode requires at least one valid field ID."
    return True, cleaned, None


def build_mode_task_instructions(
    *,
    research_mode: str,
    target_fields: Sequence[str],
    claims_to_verify: Optional[Dict[str, str]] = None,
) -> str:
    """
    Produce distinct, mode-specific task instructions so MISSING_FIELDS,
    SELECTED_FIELDS, and CROSS_VERIFICATION actually change the research task.
    """
    rmode = (research_mode or "FULL_RESEARCH").strip().upper()
    fields_str = ", ".join(target_fields) if target_fields else ", ".join(RESEARCH_13_FIELDS)

    if rmode == "MISSING_FIELDS":
        return (
            f"TASK MODE: MISSING_FIELDS\n"
            f"Focus ONLY on finding verified evidence for these missing/weak fields: [{fields_str}].\n"
            f"For all other fields outside this target scope, return value='Not Found' with confidence=0.0 unless explicitly needed for context.\n"
            f"Do NOT invent missing contacts, company size, or demand."
        )
    if rmode == "SELECTED_FIELDS":
        return (
            f"TASK MODE: SELECTED_FIELDS\n"
            f"Extract ONLY the operator-selected fields: [{fields_str}].\n"
            f"For all fields not in [{fields_str}], return value='Not Found' and confidence=0.0."
        )
    if rmode == "CROSS_VERIFICATION":
        claims_lines = []
        for fn in target_fields:
            cval = (claims_to_verify or {}).get(fn) or "(none supplied)"
            claims_lines.append(f"  - {fn}: {cval}")
        claims_block = "\n".join(claims_lines)
        return (
            f"TASK MODE: CROSS_VERIFICATION (Saved Snapshot Evidence Only — No External Search)\n"
            f"Independently verify the following existing claims against the provided website documents:\n"
            f"{claims_block}\n"
            f"Report the evidence-backed value found in the documents (or 'Not Found' if unsupported/unverifiable) "
            f"with exact evidence_excerpt and source_url."
        )
    return (
        "TASK MODE: FULL_RESEARCH\n"
        "Extract all supported facts across the 13 Lead Register fields from the provided website documents."
    )


def _normalize_compare_value(val: Optional[str]) -> str:
    return " ".join(str(val or "").strip().lower().split())


def evaluate_cross_verification_outcome(
    *,
    field_name: str,
    existing_claim: Optional[str],
    model_proposal: Optional[Dict[str, Any]],
    snapshot_urls: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """
    Return evidence-grounded cross-verification outcome:
    SUPPORTED | CONTRADICTED | INSUFFICIENT_EVIDENCE | UNVERIFIABLE.
    Never implies external verification when only saved evidence was used.
    """
    claim_norm = _normalize_compare_value(existing_claim)
    if not claim_norm or claim_norm in ("not found", "none", "null"):
        return {
            "outcome": "UNVERIFIABLE",
            "reason": "No concrete existing claim value provided for verification.",
            "verification_scope": "saved_snapshot_only",
        }

    if not isinstance(model_proposal, dict) or model_proposal.get("quarantined"):
        return {
            "outcome": "INSUFFICIENT_EVIDENCE",
            "reason": "Model output lacked grounded excerpt/source or was quarantined.",
            "verification_scope": "saved_snapshot_only",
        }

    prop_val = str(model_proposal.get("value") or "").strip()
    prop_norm = _normalize_compare_value(prop_val)
    excerpt = str(model_proposal.get("evidence_excerpt") or "").strip()
    src_url = str(model_proposal.get("source_url") or "").strip()

    if not prop_norm or prop_norm in ("not found", "none", "null") or not (excerpt or src_url):
        return {
            "outcome": "INSUFFICIENT_EVIDENCE",
            "reason": "Saved snapshot documents did not yield grounded evidence for this claim.",
            "verification_scope": "saved_snapshot_only",
        }

    if snapshot_urls is not None and src_url and src_url not in snapshot_urls:
        return {
            "outcome": "INSUFFICIENT_EVIDENCE",
            "reason": "Cited source URL is not present in the saved snapshot.",
            "verification_scope": "saved_snapshot_only",
        }

    if prop_norm == claim_norm or claim_norm in prop_norm or prop_norm in claim_norm:
        return {
            "outcome": "SUPPORTED",
            "reason": "Saved snapshot evidence corroborates the existing claim.",
            "verification_scope": "saved_snapshot_only",
        }

    return {
        "outcome": "CONTRADICTED",
        "reason": f"Saved snapshot evidence ('{prop_val}') conflicts with existing claim ('{existing_claim}').",
        "verification_scope": "saved_snapshot_only",
    }


def consolidate_field_proposals(
    *,
    proposals: Sequence[Dict[str, Any]],
    reg_record: Optional[Any] = None,
    field_reviews: Optional[Dict[str, Any]] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Consolidate multi-provider field proposals per field without silently overwriting
    prior results or resolving conflicts via model voting.
    Distinguishes:
      OPERATOR_APPROVED | CONFLICTING_VALUE | ADDITIONAL_SUPPORT |
      NEW_SUPPORTED_VALUE | UNSUPPORTED_CLAIM | INSUFFICIENT_EVIDENCE.
    Deduplicates identical (normalized_value, source_url, source_content_sha256)
    so matching models on identical evidence do not count as independent corroboration.
    """
    reviews = field_reviews or {}
    grouped: Dict[str, List[Dict[str, Any]]] = {fn: [] for fn in RESEARCH_13_FIELDS}
    for p in proposals:
        fn = p.get("field_name")
        if fn in grouped:
            grouped[fn].append(p)

    out: Dict[str, Dict[str, Any]] = {}
    for fn in RESEARCH_13_FIELDS:
        rev = reviews.get(fn)
        is_approved = bool(rev is not None and getattr(rev, "review_state", "") in ("OPERATOR_APPROVED", "OPERATOR_CORRECTED"))
        approved_val = getattr(rev, "approved_value", None) if is_approved else None
        reg_val = getattr(reg_record, fn, None) if reg_record is not None else None

        items = grouped[fn]
        valid_items = [
            it for it in items
            if it.get("validation_status") == "VALID"
            and _normalize_compare_value(it.get("proposed_value")) not in ("", "not found", "none", "null")
        ]
        quarantined_items = [it for it in items if it.get("validation_status") == "QUARANTINED"]

        # Distinct normalized values & distinct source evidence keys
        distinct_values: Dict[str, str] = {}
        distinct_sources: Set[Tuple[str, str, str]] = set()
        for it in valid_items:
            nv = _normalize_compare_value(it.get("proposed_value"))
            if nv not in distinct_values:
                distinct_values[nv] = str(it.get("proposed_value") or "")
            distinct_sources.add((
                nv,
                str(it.get("source_url") or "").strip().lower(),
                str(it.get("source_content_sha256") or "").strip().lower(),
            ))

        if is_approved:
            status = "OPERATOR_APPROVED"
            # Flag if any valid proposal conflicts with the approved value
            if any(nv != _normalize_compare_value(approved_val) for nv in distinct_values):
                status = "OPERATOR_APPROVED"
                has_conflict_warning = True
            else:
                has_conflict_warning = False
        elif len(distinct_values) > 1:
            status = "CONFLICTING_VALUE"
            has_conflict_warning = True
        elif len(distinct_values) == 1:
            # Check if there are multiple independent sources (not just 2 models on same source!)
            nv_only = next(iter(distinct_values.keys()))
            indep_sources_for_val = {s for s in distinct_sources if s[0] == nv_only and (s[1] or s[2])}
            reg_norm = _normalize_compare_value(reg_val)
            if len(indep_sources_for_val) > 1 or (reg_norm and reg_norm not in ("not found", "none", "null") and reg_norm == nv_only):
                status = "ADDITIONAL_SUPPORT"
            else:
                status = "NEW_SUPPORTED_VALUE"
            has_conflict_warning = False
        elif quarantined_items:
            status = "UNSUPPORTED_CLAIM"
            has_conflict_warning = False
        else:
            status = "INSUFFICIENT_EVIDENCE"
            has_conflict_warning = False

        out[fn] = {
            "field_name": fn,
            "consolidation_status": status,
            "is_operator_approved": is_approved,
            "approved_value": approved_val,
            "has_conflict_warning": has_conflict_warning,
            "distinct_values_count": len(distinct_values),
            "independent_sources_count": len({(s[1], s[2]) for s in distinct_sources if s[1] or s[2]}),
            "proposals": items,
        }
    return out
