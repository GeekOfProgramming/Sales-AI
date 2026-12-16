"""
sales_engine/research/research_commits.py
PHASE-02E: Auditable Research Commits & Evidence/Token/Cost Traceability.

Reconstructs logical research executions ("Research Commits") by joining existing
durable records (company_analysis_records, analysis_chunk_checkpoints,
analysis_chunk_attempts, research_plans, page_evidences, provider_field_proposals,
research_budget_cycles, research_attempt_reservations, and
company_qualification_assessments).

Invariants:
- Strictly read-only (zero DB mutations).
- Zero competing financial ledgers or double counting across commits/ledgers.
- Never recomputes historical costs from current model pricing.
- Never fabricates legacy URLs, usage, costs, or provider dispatch.
- Unknown usage or billing remains explicitly "UNKNOWN".
- Credentials, Bearer tokens, API keys, and auth headers are always redacted.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Set

_SECRET_PATTERNS = [
    re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s,;\"']+"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"(?i)((?:x-api-key|api[_-]?key|token|secret|password)\s*[=:]\s*)[^\s,;\"'&]+"),
    re.compile(r"\b(AIza[0-9A-Za-z\-_]{16,})\b"),
    re.compile(r"\b(sk-[A-Za-z0-9\-_]{16,})\b"),
    re.compile(r"\b(gsk_[A-Za-z0-9\-_]{16,})\b"),
    re.compile(r"\b(nvapi-[A-Za-z0-9\-_]{16,})\b"),
]

_DISPATCH_ATTEMPT_STATUSES = {
    "COMPLETED",
    "TRUNCATED",
    "SCHEMA_INVALID",
    "FAILED",
    "TIMEOUT",
    "PROVIDER_UNAVAILABLE",
    "HTTP_ERROR",
}


def redact_credentials(text: Optional[str]) -> Optional[str]:
    """Scrub API keys, Bearer tokens, and auth headers from diagnostic strings."""
    if not text:
        return text
    out = str(text)
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 1 and not pat.pattern.startswith(r"\b("):
            out = pat.sub(r"\1[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


def _safe_json_loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _build_evidence_item(ev_id: str, ev_map: Dict[str, Dict[str, Any]], url_fallback: Optional[str] = None) -> Dict[str, Any]:
    meta = ev_map.get(ev_id) or {}
    text = (meta.get("cleaned_text") or "").strip()
    excerpt = text[:220] + ("..." if len(text) > 220 else "") if text else ""
    return {
        "evidence_id": ev_id,
        "url": meta.get("resolved_url") or meta.get("requested_url") or url_fallback or "UNKNOWN",
        "title": meta.get("title") or "",
        "page_type": meta.get("page_type") or "",
        "body_content_sha256": meta.get("body_content_sha256") or meta.get("content_sha256") or "",
        "excerpt": excerpt,
    }


def build_research_commits_history(
    *,
    candidate_id: str,
    snap_store: Any,
    budget_store: Optional[Any] = None,
    provider_filter: Optional[str] = None,
    mode_filter: Optional[str] = None,
    status_filter: Optional[str] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """
    Read-only projection of Research Commits and cumulative financial state for `candidate_id`.
    """
    empty_result: Dict[str, Any] = {
        "candidate_id": candidate_id,
        "commits": [],
        "total_count": 0,
        "filtered_count": 0,
        "available_providers": [],
        "available_modes": [],
        "available_statuses": [],
        "cycle_summary": None,
    }
    if not snap_store or not getattr(snap_store, "db_path", None) or not snap_store.db_path.exists():
        return empty_result

    with snap_store._get_connection() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(company_analysis_records);").fetchall()}
        rows = conn.execute(
            """
            SELECT * FROM company_analysis_records
            WHERE candidate_id = ?
            ORDER BY created_at DESC
            LIMIT ?;
            """,
            (candidate_id, limit),
        ).fetchall()

        if not rows:
            return empty_result

        # Load candidate-isolated supporting tables
        chk_rows = conn.execute(
            "SELECT * FROM analysis_chunk_checkpoints WHERE candidate_id = ? ORDER BY chunk_index ASC;",
            (candidate_id,),
        ).fetchall()
        att_rows = conn.execute(
            "SELECT * FROM analysis_chunk_attempts WHERE candidate_id = ? ORDER BY created_at ASC;",
            (candidate_id,),
        ).fetchall()
        plan_rows = conn.execute(
            "SELECT * FROM research_plans WHERE candidate_id = ? ORDER BY updated_at DESC;",
            (candidate_id,),
        ).fetchall()
        prop_rows = conn.execute(
            "SELECT * FROM provider_field_proposals WHERE candidate_id = ? ORDER BY created_at ASC;",
            (candidate_id,),
        ).fetchall()
        ev_rows = conn.execute(
            """
            SELECT snapshot_id, evidence_id, requested_url, resolved_url, page_type,
                   title, content_sha256, body_content_sha256, cleaned_text
            FROM page_evidences
            WHERE snapshot_id IN (SELECT snapshot_id FROM research_snapshots WHERE candidate_id = ?);
            """,
            (candidate_id,),
        ).fetchall()
        qual_rows = conn.execute(
            """
            SELECT assessment_id, assessment_version, snapshot_id, assessment_status,
                   company_tier, strategic_relevance_score, priority_recommendation, created_at
            FROM company_qualification_assessments
            WHERE candidate_id = ?
            ORDER BY assessment_version DESC, created_at DESC;
            """,
            (candidate_id,),
        ).fetchall()

        # Check if budget tables exist in the same DB (or use budget_store.db_path)
        res_rows: List[Any] = []
        cycle_rows: List[Any] = []
        b_conn = conn
        close_b_conn = False
        if budget_store is not None and getattr(budget_store, "db_path", None):
            from pathlib import Path as _Path
            b_p = _Path(str(budget_store.db_path)).resolve()
            s_p = _Path(str(snap_store.db_path)).resolve()
            if b_p != s_p and b_p.exists():
                b_conn = budget_store._connect() if hasattr(budget_store, "_connect") else budget_store._get_connection()
                close_b_conn = True
        try:
            btables = {r[0] for r in b_conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()}
            if "research_attempt_reservations" in btables:
                res_rows = b_conn.execute(
                    "SELECT * FROM research_attempt_reservations WHERE candidate_id = ? ORDER BY created_at ASC;",
                    (candidate_id,),
                ).fetchall()
            if "research_budget_cycles" in btables:
                cycle_rows = b_conn.execute(
                    "SELECT * FROM research_budget_cycles WHERE candidate_id = ? ORDER BY created_at DESC;",
                    (candidate_id,),
                ).fetchall()
        finally:
            if close_b_conn:
                b_conn.close()

    # Index supporting records by analysis_id / snapshot_id / plan_id
    chunks_by_analysis: Dict[str, List[Dict[str, Any]]] = {}
    for r in chk_rows:
        d = dict(r)
        chunks_by_analysis.setdefault(d["analysis_id"], []).append(d)

    attempts_by_analysis: Dict[str, List[Dict[str, Any]]] = {}
    for r in att_rows:
        d = dict(r)
        attempts_by_analysis.setdefault(d["analysis_id"], []).append(d)

    plans_by_id: Dict[str, Dict[str, Any]] = {}
    plans_by_snap: Dict[str, Dict[str, Any]] = {}
    for r in plan_rows:
        d = dict(r)
        plans_by_id[d["plan_id"]] = d
        plans_by_snap.setdefault(d["snapshot_id"], d)

    props_by_analysis: Dict[str, List[Dict[str, Any]]] = {}
    for r in prop_rows:
        d = dict(r)
        props_by_analysis.setdefault(d["analysis_id"], []).append(d)

    ev_by_snap: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for r in ev_rows:
        d = dict(r)
        ev_by_snap.setdefault(d["snapshot_id"], {})[d["evidence_id"]] = d

    qual_by_snap: Dict[str, Dict[str, Any]] = {}
    for r in qual_rows:
        d = dict(r)
        qual_by_snap.setdefault(d["snapshot_id"], d)

    res_by_analysis: Dict[str, List[Dict[str, Any]]] = {}
    for r in res_rows:
        d = dict(r)
        res_by_analysis.setdefault(d["analysis_id"], []).append(d)

    commits: List[Dict[str, Any]] = []
    providers_set: Set[str] = set()
    modes_set: Set[str] = set()
    statuses_set: Set[str] = set()

    for raw_row in rows:
        row = dict(raw_row)
        aid = row["analysis_id"]
        sid = row["snapshot_id"]
        ev_map = ev_by_snap.get(sid, {})
        an_chunks = chunks_by_analysis.get(aid, [])
        an_attempts = attempts_by_analysis.get(aid, [])
        an_props = props_by_analysis.get(aid, [])
        an_res = res_by_analysis.get(aid, [])

        plan_id = row.get("plan_id") if "plan_id" in cols else None
        if not plan_id and an_chunks:
            plan_id = an_chunks[0].get("plan_id")
        plan = plans_by_id.get(plan_id) if plan_id else plans_by_snap.get(sid)

        commit_id = (row.get("research_commit_id") if "research_commit_id" in cols else None) or f"rc_legacy_{aid}"
        is_legacy_incomplete = not bool(row.get("research_commit_id") if "research_commit_id" in cols else None)

        rmode = (row.get("research_mode") if "research_mode" in cols else None) or (plan or {}).get("research_mode") or "UNKNOWN"
        transport = (row.get("transport") if "transport" in cols else None) or (an_chunks[0].get("transport") if an_chunks else None) or (plan or {}).get("transport") or "UNKNOWN"
        pricing_ver = (row.get("pricing_version") if "pricing_version" in cols else None) or (an_chunks[0].get("pricing_version") if an_chunks else None) or (plan or {}).get("pricing_version") or "UNKNOWN"
        vocab_ver = (row.get("vocabulary_version") if "vocabulary_version" in cols else None) or (plan or {}).get("vocabulary_version") or "UNKNOWN"
        kb_ver = (row.get("knowledge_version") if "knowledge_version" in cols else None) or (an_chunks[0].get("knowledge_provenance") if an_chunks else None) or (plan or {}).get("knowledge_provenance") or "UNKNOWN"
        sel_fp = (row.get("selection_plan_fingerprint") if "selection_plan_fingerprint" in cols else None) or (an_chunks[0].get("selection_plan_fingerprint") if an_chunks else None) or (plan or {}).get("selection_plan_fingerprint") or "UNKNOWN"
        req_fp = (row.get("request_fingerprint") if "request_fingerprint" in cols else None) or (an_chunks[0].get("request_fingerprint") if an_chunks else None) or "UNKNOWN"
        batch_stage = (row.get("batch_stage") if "batch_stage" in cols else None) or (an_chunks[0].get("batch_stage") if an_chunks else None) or (plan or {}).get("stage") or "UNKNOWN"
        operator_id = (row.get("operator_id") if "operator_id" in cols else None) or "UNKNOWN"
        snap_chk = (row.get("snapshot_checksum") if "snapshot_checksum" in cols else None) or (an_chunks[0].get("snapshot_checksum") if an_chunks else None) or (plan or {}).get("snapshot_checksum") or "UNKNOWN"

        requested_fields = _safe_json_loads(row.get("requested_fields_json") if "requested_fields_json" in cols else None, [])
        if not requested_fields and plan:
            requested_fields = _safe_json_loads(plan.get("target_fields_json"), [])
        if not requested_fields and an_chunks:
            requested_fields = _safe_json_loads(an_chunks[0].get("requested_fields_json"), [])

        # Selected vs Planned vs Actually Dispatched Evidence
        selected_ids: List[str] = []
        if plan:
            selected_ids = list(dict.fromkeys(
                _safe_json_loads(plan.get("initial_evidence_ids_json"), [])
                + _safe_json_loads(plan.get("supplementary_evidence_ids_json"), [])
            ))

        planned_ids: List[str] = _safe_json_loads(row.get("planned_evidence_ids_json") if "planned_evidence_ids_json" in cols else None, [])
        if not planned_ids and an_chunks:
            seen_p: List[str] = []
            for ch in an_chunks:
                for eid in _safe_json_loads(ch.get("evidence_ids_json"), []):
                    if eid not in seen_p:
                        seen_p.append(eid)
            planned_ids = seen_p

        explicit_dispatched_ids = _safe_json_loads(row.get("dispatched_evidence_ids_json") if "dispatched_evidence_ids_json" in cols else None, None)
        explicit_dispatched_urls = _safe_json_loads(row.get("dispatched_urls_json") if "dispatched_urls_json" in cols else None, [])

        dispatched_ids: List[str] = []
        dispatch_verified = False
        if isinstance(explicit_dispatched_ids, list):
            dispatched_ids = list(dict.fromkeys(explicit_dispatched_ids))
            dispatch_verified = True
        else:
            # Reconstruct ONLY from chunks/attempts that actually executed a provider call
            dispatched_chunk_indices = {
                a.get("chunk_index") for a in an_attempts if a.get("status") in _DISPATCH_ATTEMPT_STATUSES
            }
            seen_d: List[str] = []
            for ch in an_chunks:
                if ch.get("status") in _DISPATCH_ATTEMPT_STATUSES or ch.get("chunk_index") in dispatched_chunk_indices:
                    for eid in _safe_json_loads(ch.get("evidence_ids_json"), []):
                        if eid not in seen_d:
                            seen_d.append(eid)
            if seen_d:
                dispatched_ids = seen_d
                dispatch_verified = True

        dispatched_set = set(dispatched_ids)
        not_dispatched_ids = _safe_json_loads(row.get("selected_not_dispatched_ids_json") if "selected_not_dispatched_ids_json" in cols else None, None)
        if not isinstance(not_dispatched_ids, list):
            base_sel = selected_ids or planned_ids
            not_dispatched_ids = [eid for eid in base_sel if eid not in dispatched_set]

        omitted_reasons = _safe_json_loads(row.get("omitted_pages_reasons_json"), {})
        omitted_pages = [{"url": u, "reason": rsn} for u, rsn in omitted_reasons.items()]

        selected_evidence = [_build_evidence_item(eid, ev_map) for eid in selected_ids]
        planned_evidence = [_build_evidence_item(eid, ev_map) for eid in planned_ids]
        dispatched_evidence = [
            _build_evidence_item(eid, ev_map, explicit_dispatched_urls[idx] if idx < len(explicit_dispatched_urls) else None)
            for idx, eid in enumerate(dispatched_ids)
        ]
        selected_not_dispatched = [_build_evidence_item(eid, ev_map) for eid in not_dispatched_ids]

        # Token & Cost Accounting (no double counting, no historical recomputation)
        seen_res_ids: Set[str] = set()
        unique_res: List[Dict[str, Any]] = []
        for rs in an_res:
            rid = rs.get("reservation_id")
            if rid and rid not in seen_res_ids:
                seen_res_ids.add(rid)
                unique_res.append(rs)

        est_in: Any = "UNKNOWN"
        est_out: Any = "UNKNOWN"
        conf_in: Any = row.get("input_tokens") if row.get("input_tokens") is not None else "UNKNOWN"
        conf_out: Any = row.get("output_tokens") if row.get("output_tokens") is not None else "UNKNOWN"

        paid_equiv_usd: Any = "UNKNOWN"
        actual_billed_usd: Any = "UNKNOWN"
        active_res_micro = 0
        uncertain_micro = 0
        released_micro = 0

        if unique_res:
            res_conf_in = [r["confirmed_input_tokens"] for r in unique_res if r.get("confirmed_input_tokens") is not None]
            res_conf_out = [r["confirmed_output_tokens"] for r in unique_res if r.get("confirmed_output_tokens") is not None]
            if res_conf_in:
                conf_in = sum(res_conf_in)
            if res_conf_out:
                conf_out = sum(res_conf_out)

            confirmed_micro_list = [r["confirmed_micro_usd"] for r in unique_res if r.get("confirmed_micro_usd") is not None]
            if confirmed_micro_list:
                paid_equiv_usd = round(sum(confirmed_micro_list) / 1_000_000.0, 6)
            elif row.get("cost_estimate") is not None:
                paid_equiv_usd = round(float(row["cost_estimate"]), 6)

            # Reservation settlement (confirmed_micro_usd) is local paid-equivalent accounting,
            # NOT verified actual provider billing unless explicit provider billing evidence exists.
            if unique_res and all(bool(r.get("billing_verified")) and r.get("actual_billed_micro_usd") is not None for r in unique_res):
                actual_billed_usd = round(sum(r["actual_billed_micro_usd"] for r in unique_res) / 1_000_000.0, 6)

            from sales_engine.research.research_budget import (
                RESERVATION_RELEASED,
                RESERVATION_RESERVED,
                RESERVATION_UNCERTAIN_USAGE,
            )

            for r in unique_res:
                st = (r.get("status") or "").upper()
                if st == RESERVATION_RESERVED:
                    active_res_micro += int(r.get("estimated_max_micro_usd") or 0)
                elif st in (RESERVATION_UNCERTAIN_USAGE, "UNCERTAIN"):
                    uncertain_micro += int(r.get("estimated_max_micro_usd") or 0)
                elif st == RESERVATION_RELEASED:
                    released_micro += int(r.get("estimated_max_micro_usd") or 0)
        elif row.get("cost_estimate") is not None and not is_legacy_incomplete:
            paid_equiv_usd = round(float(row["cost_estimate"]), 6)
        elif row.get("cost_estimate") is not None and (row.get("provider_calls_count") or 0) > 0:
            paid_equiv_usd = round(float(row["cost_estimate"]), 6)

        # Redact credentials in chunks, attempts, and diagnostics
        chunk_views = [
            {
                "chunk_record_id": ch.get("chunk_record_id"),
                "chunk_index": ch.get("chunk_index"),
                "total_chunks": ch.get("total_chunks"),
                "status": ch.get("status"),
                "evidence_ids": _safe_json_loads(ch.get("evidence_ids_json"), []),
                "input_tokens": ch.get("input_tokens"),
                "output_tokens": ch.get("output_tokens"),
                "cost_estimate": ch.get("cost_estimate"),
                "error_message": redact_credentials(ch.get("error_message")),
            }
            for ch in an_chunks
        ]
        attempt_views = [
            {
                "attempt_id": at.get("attempt_id"),
                "chunk_index": at.get("chunk_index"),
                "status": at.get("status"),
                "created_at": at.get("created_at"),
                "completed_at": at.get("completed_at"),
                "input_tokens": at.get("input_tokens"),
                "output_tokens": at.get("output_tokens"),
                "cost_estimate": at.get("cost_estimate"),
                "error_message": redact_credentials(at.get("error_message")),
            }
            for at in an_attempts
        ]

        prov = row.get("provider") or "UNKNOWN"
        st = row.get("status") or "UNKNOWN"
        providers_set.add(prov)
        modes_set.add(rmode)
        statuses_set.add(st)

        # Accurate physical dispatch & retry counters (DTA-06)
        physical_attempts_count = len(unique_res) if unique_res else (row.get("provider_calls_count") or 0)
        dispatched_chunks_count = (
            len({r.get("chunk_index") for r in unique_res if r.get("chunk_index") is not None})
            if unique_res
            else (len(chunk_views) or (row.get("chunks_count") or 0))
        )
        computed_retry_count = (
            max(0, physical_attempts_count - max(1, dispatched_chunks_count))
            if physical_attempts_count > 0
            else 0
        )

        commit_obj = {
            "research_commit_id": commit_id,
            "is_legacy_incomplete": is_legacy_incomplete,
            "analysis_id": aid,
            "candidate_id": candidate_id,
            "cycle_id": row.get("cycle_id"),
            "plan_id": plan_id,
            "batch_stage": batch_stage,
            "snapshot_id": sid,
            "snapshot_checksum": snap_chk,
            "research_mode": rmode,
            "requested_fields": requested_fields,
            "provider": prov,
            "model": row.get("model") or "UNKNOWN",
            "transport": transport,
            "created_at": row.get("created_at"),
            "status": st,
            "knowledge_version": kb_ver,
            "vocabulary_version": vocab_ver,
            "pricing_version": pricing_ver,
            "selection_plan_fingerprint": sel_fp,
            "request_fingerprint": req_fp,
            "operator_id": operator_id,
            "diagnostic_info": redact_credentials(row.get("diagnostic_info")),
            "analyzed_pages_count": row.get("analyzed_pages_count") or 0,
            "chunks_count": row.get("chunks_count") or len(chunk_views),
            "omitted_pages_count": row.get("omitted_pages_count") or len(omitted_pages),
            "provider_calls_count": physical_attempts_count,
            "physical_attempts_count": physical_attempts_count,
            "dispatch_verified": dispatch_verified,
            "selected_evidence": selected_evidence,
            "planned_evidence": planned_evidence,
            "dispatched_evidence": dispatched_evidence,
            "selected_not_dispatched": selected_not_dispatched,
            "omitted_pages": omitted_pages,
            "chunks": chunk_views,
            "attempts": attempt_views,
            "retry_count": computed_retry_count,
            "field_proposals": [
                {
                    "field_name": p.get("field_name"),
                    "proposed_value": p.get("proposed_value"),
                    "source_url": p.get("source_url"),
                    "evidence_excerpt": p.get("evidence_excerpt"),
                    "validation_status": p.get("validation_status"),
                    "verification_outcome": p.get("verification_outcome"),
                }
                for p in an_props
            ],
            "tokens_and_costs": {
                "estimated_input_tokens": est_in,
                "estimated_output_tokens": est_out,
                "confirmed_input_tokens": conf_in,
                "confirmed_output_tokens": conf_out,
                "paid_equivalent_cost_usd": paid_equiv_usd,
                "actual_billed_cost_usd": actual_billed_usd,
                "active_reservations_micro_usd": active_res_micro,
                "uncertain_exposure_micro_usd": uncertain_micro,
                "released_reservations_micro_usd": released_micro,
                "reservations": [
                    {
                        "reservation_id": rs.get("reservation_id"),
                        "attempt_key": rs.get("attempt_key"),
                        "chunk_index": rs.get("chunk_index"),
                        "attempt_number": rs.get("attempt_number"),
                        "status": rs.get("status"),
                        "usage_certainty": rs.get("usage_certainty"),
                        "estimated_max_micro_usd": rs.get("estimated_max_micro_usd"),
                        "confirmed_micro_usd": rs.get("confirmed_micro_usd"),
                        "global_reservation_id": rs.get("global_reservation_id"),
                        "authorization_ref": rs.get("authorization_ref"),
                    }
                    for rs in unique_res
                ],
            },
            "qualification_ref": qual_by_snap.get(sid),
        }
        commits.append(commit_obj)

    filtered = commits
    if provider_filter:
        pf = provider_filter.strip().lower()
        filtered = [c for c in filtered if (c["provider"] or "").lower() == pf]
    if mode_filter:
        mf = mode_filter.strip().upper()
        filtered = [c for c in filtered if (c["research_mode"] or "").upper() == mf]
    if status_filter:
        sf = status_filter.strip().upper()
        filtered = [c for c in filtered if (c["status"] or "").upper() == sf]

    cycle_summary = None
    if cycle_rows:
        active_c = dict(cycle_rows[0])
        if budget_store is not None and hasattr(budget_store, "get_cycle_status"):
            try:
                cycle_summary = budget_store.get_cycle_status(active_c["cycle_id"])
            except Exception:
                cycle_summary = None
        if cycle_summary is None:
            cycle_summary = {
                "cycle_id": active_c["cycle_id"],
                "budget_level": active_c["budget_level"],
                "authorized_cap_micro_usd": active_c["authorized_cap_micro_usd"],
                "status": active_c["status"],
            }
        # Ensure consistent alias so Research History and Research Review display identical remaining authorization
        if "available_budget_micro_usd" in cycle_summary and "available_micro_usd" not in cycle_summary:
            cycle_summary["available_micro_usd"] = cycle_summary["available_budget_micro_usd"]

    return {
        "candidate_id": candidate_id,
        "commits": filtered,
        "total_count": len(commits),
        "filtered_count": len(filtered),
        "available_providers": sorted(providers_set),
        "available_modes": sorted(modes_set),
        "available_statuses": sorted(statuses_set),
        "cycle_summary": cycle_summary,
    }
