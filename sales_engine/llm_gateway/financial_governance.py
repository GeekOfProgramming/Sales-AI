"""
Shared read-only financial aggregation service (PHASE-02-STAB-03).

Uses integer micro-USD arithmetic (1 USD = 1_000_000 micro-USD) across the three
authoritative stores without creating a competing financial ledger or performing
any write/reconciliation/reset operations:
  1. llm_usage.db (llm_reservations) — authoritative global ceilings & spend.
  2. research_cache.sqlite3 (research_budget_cycles, research_attempt_reservations)
     — authoritative company research cycles & attempt-level research exposure.
  3. sales_outreach.db (discovery_ai_authorizations, discovery_ai_reservations)
     — authoritative discovery run authorizations & exposure.

Cross-ledger correlation uses global_reservation_id to prevent double counting
between global llm_reservations and research/discovery reservations.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from sales_engine.llm_gateway.budget_ledger import BudgetPolicyConfig
from sales_engine.llm_gateway.six_provider_registry import SIX_PROVIDER_SPECS
from sales_engine.research.research_budget import (
    BUDGET_LEVELS_MICRO_USD,
    RESERVATION_CONFIRMED,
    RESERVATION_RELEASED,
    RESERVATION_RESERVED,
    RESERVATION_UNCERTAIN_USAGE,
)

MICRO_PER_USD = 1_000_000


def usd_to_micro(value: Optional[float]) -> Optional[int]:
    if value is None:
        return None
    return int(round(float(value) * MICRO_PER_USD))


def micro_to_usd(micro: Optional[int]) -> Optional[float]:
    if micro is None:
        return None
    return round(int(micro) / float(MICRO_PER_USD), 6)


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?;",
        (table,),
    ).fetchone()
    return row is not None


def _read_llm_reservations(
    llm_db_path: Optional[Path],
) -> Tuple[bool, List[Dict[str, Any]], Optional[str]]:
    if llm_db_path is None or not Path(llm_db_path).exists():
        return False, [], f"Global ledger unavailable ({llm_db_path})"
    try:
        with _connect_ro(Path(llm_db_path)) as conn:
            if not _table_exists(conn, "llm_reservations"):
                return False, [], "llm_reservations table missing in llm_usage.db"
            rows = [dict(r) for r in conn.execute("SELECT * FROM llm_reservations ORDER BY created_at DESC;").fetchall()]
            return True, rows, None
    except Exception as exc:
        return False, [], f"Global ledger read error: {exc}"


def _read_research_store(
    research_db_path: Optional[Path],
) -> Tuple[bool, List[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    if research_db_path is None or not Path(research_db_path).exists():
        return False, [], [], f"Research cache DB unavailable ({research_db_path})"
    try:
        with _connect_ro(Path(research_db_path)) as conn:
            cycles: List[Dict[str, Any]] = []
            reservations: List[Dict[str, Any]] = []
            if _table_exists(conn, "research_budget_cycles"):
                cycles = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM research_budget_cycles ORDER BY updated_at DESC;").fetchall()
                ]
            if _table_exists(conn, "research_attempt_reservations"):
                reservations = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM research_attempt_reservations ORDER BY created_at DESC;").fetchall()
                ]
            return True, cycles, reservations, None
    except Exception as exc:
        return False, [], [], f"Research cache read error: {exc}"


def _read_discovery_store(
    sales_db_path: Optional[Path],
) -> Tuple[bool, List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Dict[str, Any]], Optional[str]]:
    if sales_db_path is None or not Path(sales_db_path).exists():
        return False, [], [], {}, f"Operational DB unavailable ({sales_db_path})"
    try:
        with _connect_ro(Path(sales_db_path)) as conn:
            auths: List[Dict[str, Any]] = []
            reservations: List[Dict[str, Any]] = []
            cand_map: Dict[str, Dict[str, Any]] = {}
            if _table_exists(conn, "discovery_ai_authorizations"):
                auths = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM discovery_ai_authorizations ORDER BY created_at DESC;").fetchall()
                ]
            if _table_exists(conn, "discovery_ai_reservations"):
                reservations = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM discovery_ai_reservations ORDER BY created_at DESC;").fetchall()
                ]
            if _table_exists(conn, "candidate_companies"):
                for r in conn.execute("SELECT candidate_id, company_name, company_domain FROM candidate_companies;").fetchall():
                    cand_map[r["candidate_id"]] = dict(r)
            return True, auths, reservations, cand_map, None
    except Exception as exc:
        return False, [], [], {}, f"Operational DB read error: {exc}"


def _norm_provider(pid: Optional[str]) -> str:
    p = (pid or "").strip().lower()
    if p in SIX_PROVIDER_SPECS:
        return p
    return "unattributed"


def build_provider_financial_summary(
    *,
    llm_db_path: Optional[Path] = None,
    research_db_path: Optional[Path] = None,
    sales_db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Aggregate provider-level confirmed tokens, paid-equivalent cost, actual billed cost,
    active reservations, and uncertain exposure without double counting across ledgers.
    """
    llm_ok, llm_rows, llm_err = _read_llm_reservations(llm_db_path)
    res_ok, _, res_rows, res_err = _read_research_store(research_db_path)
    disc_ok, _, disc_rows, _, disc_err = _read_discovery_store(sales_db_path)

    warnings: List[str] = [e for e in (llm_err, res_err, disc_err) if e]
    any_available = llm_ok or res_ok or disc_ok

    buckets: Dict[str, Dict[str, Any]] = {}
    for pid in list(SIX_PROVIDER_SPECS.keys()) + ["unattributed"]:
        buckets[pid] = {
            "provider_id": pid,
            "confirmed_tokens": 0,
            "paid_equivalent_micro_usd": 0,
            "actual_billed_micro_usd": 0,
            "has_verified_billing": False,
            "has_unverified_billing": False,
            "active_reserved_micro_usd": 0,
            "uncertain_exposure_micro_usd": 0,
            "models": {},
        }

    def _model_bucket(pid: str, model_id: Optional[str]) -> Dict[str, Any]:
        mid = (model_id or "").strip() or "UNKNOWN"
        mb = buckets[pid]["models"].get(mid)
        if mb is None:
            mb = {
                "model_id": mid,
                "confirmed_tokens": 0,
                "paid_equivalent_micro_usd": 0,
                "actual_billed_micro_usd": 0,
                "has_verified_billing": False,
                "active_reserved_micro_usd": 0,
                "uncertain_exposure_micro_usd": 0,
            }
            buckets[pid]["models"][mid] = mb
        return mb

    seen_global_ids: Set[str] = set()
    for row in llm_rows:
        rid = row.get("reservation_id")
        if rid:
            seen_global_ids.add(rid)
        pid = _norm_provider(row.get("provider_id"))
        mid = row.get("model")
        b = buckets[pid]
        mb = _model_bucket(pid, mid)
        st = (row.get("status") or "").upper()
        if st == "RECONCILED":
            in_t = int(row.get("reported_input_tokens") or 0)
            out_t = int(row.get("reported_output_tokens") or 0)
            tok = in_t + out_t
            cost_m = usd_to_micro(row.get("final_cost_usd")) or 0
            b["confirmed_tokens"] += tok
            mb["confirmed_tokens"] += tok
            b["paid_equivalent_micro_usd"] += cost_m
            mb["paid_equivalent_micro_usd"] += cost_m
            prov = (row.get("spend_provenance") or "").upper()
            if prov == "ACTUAL_BILLED" and row.get("billable_cost_usd") is not None:
                bill_m = usd_to_micro(row.get("billable_cost_usd")) or 0
                b["actual_billed_micro_usd"] += bill_m
                mb["actual_billed_micro_usd"] += bill_m
                b["has_verified_billing"] = True
                mb["has_verified_billing"] = True
            else:
                b["has_unverified_billing"] = True
        elif st == "RESERVED":
            res_m = usd_to_micro(row.get("reserved_usd")) or 0
            b["active_reserved_micro_usd"] += res_m
            mb["active_reserved_micro_usd"] += res_m
        elif st == "UNCERTAIN":
            unc_m = usd_to_micro(row.get("final_cost_usd") if row.get("final_cost_usd") is not None else row.get("reserved_usd")) or 0
            b["uncertain_exposure_micro_usd"] += unc_m
            mb["uncertain_exposure_micro_usd"] += unc_m

    # Add unlinked research_attempt_reservations not already in llm_reservations
    for row in res_rows:
        gid = row.get("global_reservation_id")
        if gid and gid in seen_global_ids:
            continue
        pid = _norm_provider(row.get("provider"))
        mid = row.get("model")
        b = buckets[pid]
        mb = _model_bucket(pid, mid)
        st = (row.get("status") or "").upper()
        if st == RESERVATION_CONFIRMED:
            tok = int(row.get("confirmed_input_tokens") or 0) + int(row.get("confirmed_output_tokens") or 0)
            cost_m = int(row.get("confirmed_micro_usd") or 0)
            b["confirmed_tokens"] += tok
            mb["confirmed_tokens"] += tok
            b["paid_equivalent_micro_usd"] += cost_m
            mb["paid_equivalent_micro_usd"] += cost_m
            b["has_unverified_billing"] = True
        elif st == RESERVATION_RESERVED:
            res_m = int(row.get("estimated_max_micro_usd") or 0)
            b["active_reserved_micro_usd"] += res_m
            mb["active_reserved_micro_usd"] += res_m
        elif st in (RESERVATION_UNCERTAIN_USAGE, "UNCERTAIN"):
            unc_m = int(row.get("estimated_max_micro_usd") or 0)
            b["uncertain_exposure_micro_usd"] += unc_m
            mb["uncertain_exposure_micro_usd"] += unc_m

    # Add unlinked discovery_ai_reservations not already in llm_reservations
    for row in disc_rows:
        gid = row.get("global_reservation_id")
        if gid and gid in seen_global_ids:
            continue
        pid = _norm_provider(row.get("provider_id"))
        mid = row.get("model_id")
        b = buckets[pid]
        mb = _model_bucket(pid, mid)
        st = (row.get("status") or "").upper()
        if st == "CONFIRMED":
            tok = int(row.get("confirmed_input_tokens") or 0) + int(row.get("confirmed_output_tokens") or 0)
            cost_m = int(row.get("confirmed_micro_usd") or 0)
            b["confirmed_tokens"] += tok
            mb["confirmed_tokens"] += tok
            b["paid_equivalent_micro_usd"] += cost_m
            mb["paid_equivalent_micro_usd"] += cost_m
            b["has_unverified_billing"] = True
        elif st == "RESERVED":
            res_m = int(row.get("estimated_max_micro_usd") or 0)
            b["active_reserved_micro_usd"] += res_m
            mb["active_reserved_micro_usd"] += res_m
        elif st in ("UNCERTAIN", RESERVATION_UNCERTAIN_USAGE):
            unc_m = int(row.get("estimated_max_micro_usd") or 0)
            b["uncertain_exposure_micro_usd"] += unc_m
            mb["uncertain_exposure_micro_usd"] += unc_m

    out_providers: Dict[str, Dict[str, Any]] = {}
    for pid, b in buckets.items():
        if not any_available:
            out_providers[pid] = {
                "provider_id": pid,
                "available": False,
                "confirmed_tokens": None,
                "paid_equivalent_usd": None,
                "actual_billed_usd": None,
                "active_reserved_usd": None,
                "uncertain_exposure_usd": None,
                "models": [],
            }
            continue
        out_providers[pid] = {
            "provider_id": pid,
            "available": True,
            "confirmed_tokens": b["confirmed_tokens"],
            "paid_equivalent_usd": micro_to_usd(b["paid_equivalent_micro_usd"]),
            "actual_billed_usd": (
                micro_to_usd(b["actual_billed_micro_usd"])
                if b["has_verified_billing"] and not b["has_unverified_billing"]
                else None
            ),
            "active_reserved_usd": micro_to_usd(b["active_reserved_micro_usd"]),
            "uncertain_exposure_usd": micro_to_usd(b["uncertain_exposure_micro_usd"]),
            "models": [
                {
                    "model_id": mb["model_id"],
                    "confirmed_tokens": mb["confirmed_tokens"],
                    "paid_equivalent_usd": micro_to_usd(mb["paid_equivalent_micro_usd"]),
                    "actual_billed_usd": micro_to_usd(mb["actual_billed_micro_usd"]) if mb["has_verified_billing"] else None,
                    "active_reserved_usd": micro_to_usd(mb["active_reserved_micro_usd"]),
                    "uncertain_exposure_usd": micro_to_usd(mb["uncertain_exposure_micro_usd"]),
                }
                for mb in sorted(b["models"].values(), key=lambda x: x["model_id"])
            ],
        }

    return {
        "available": any_available,
        "stores": {"llm_usage": llm_ok, "research_cache": res_ok, "sales_outreach": disc_ok},
        "warnings": warnings,
        "providers": out_providers,
    }


def build_financial_governance_view(
    *,
    sales_db_path: Optional[Path],
    research_db_path: Optional[Path],
    llm_db_path: Optional[Path],
    page: int = 1,
    page_size: int = 25,
    provider_filter: Optional[str] = None,
    status_filter: Optional[str] = None,
    scope_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Build the unified read-only Central Financial Governance view.
    Zero database mutations.
    """
    policy = BudgetPolicyConfig()
    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%Y-%m-%d")
    month_str = now_utc.strftime("%Y-%m")

    llm_ok, llm_rows, llm_err = _read_llm_reservations(llm_db_path)
    res_ok, cycles, res_rows, res_err = _read_research_store(research_db_path)
    disc_ok, disc_auths, disc_rows, cand_map, disc_err = _read_discovery_store(sales_db_path)
    prov_summary = build_provider_financial_summary(
        llm_db_path=llm_db_path,
        research_db_path=research_db_path,
        sales_db_path=sales_db_path,
    )

    warnings = [e for e in (llm_err, res_err, disc_err) if e]

    # A. Overview (authoritative global caps from llm_reservations)
    daily_cap_m = usd_to_micro(policy.daily_limit_usd) or 1_000_000
    monthly_cap_m = usd_to_micro(policy.monthly_limit_usd) or 15_000_000
    per_req_cap_m = usd_to_micro(policy.max_request_spend_usd) or 100_000

    if llm_ok:
        g_tokens = 0
        g_paid_m = 0
        g_reserved_m = 0
        g_uncertain_m = 0
        g_billed_m = 0
        has_verified = False
        has_unverified = False
        day_exposure_m = 0
        month_exposure_m = 0
        unattributed_count = 0

        for r in llm_rows:
            if _norm_provider(r.get("provider_id")) == "unattributed" or not (r.get("model") or "").strip():
                unattributed_count += 1
            st = (r.get("status") or "").upper()
            row_day = r.get("date_day")
            row_month = r.get("year_month")
            row_exp_m = 0
            if st == "RECONCILED":
                g_tokens += int(r.get("reported_input_tokens") or 0) + int(r.get("reported_output_tokens") or 0)
                c_m = usd_to_micro(r.get("final_cost_usd")) or 0
                g_paid_m += c_m
                row_exp_m = c_m
                if (r.get("spend_provenance") or "").upper() == "ACTUAL_BILLED" and r.get("billable_cost_usd") is not None:
                    g_billed_m += usd_to_micro(r.get("billable_cost_usd")) or 0
                    has_verified = True
                else:
                    has_unverified = True
            elif st == "RESERVED":
                r_m = usd_to_micro(r.get("reserved_usd")) or 0
                g_reserved_m += r_m
                row_exp_m = r_m
            elif st == "UNCERTAIN":
                u_m = usd_to_micro(r.get("final_cost_usd") if r.get("final_cost_usd") is not None else r.get("reserved_usd")) or 0
                g_uncertain_m += u_m
                row_exp_m = u_m

            if row_day == today_str:
                day_exposure_m += row_exp_m
            if row_month == month_str:
                month_exposure_m += row_exp_m

        overview = {
            "available": True,
            "daily_cap_usd": micro_to_usd(daily_cap_m),
            "monthly_cap_usd": micro_to_usd(monthly_cap_m),
            "per_request_cap_usd": micro_to_usd(per_req_cap_m),
            "confirmed_tokens": g_tokens,
            "confirmed_paid_eq_usd": micro_to_usd(g_paid_m),
            "actual_billed_usd": micro_to_usd(g_billed_m) if has_verified and not has_unverified else None,
            "active_reserved_usd": micro_to_usd(g_reserved_m),
            "uncertain_exposure_usd": micro_to_usd(g_uncertain_m),
            "remaining_daily_usd": micro_to_usd(max(0, daily_cap_m - day_exposure_m)),
            "remaining_monthly_usd": micro_to_usd(max(0, monthly_cap_m - month_exposure_m)),
            "unattributed_count": unattributed_count,
            "today_utc": today_str,
            "month_utc": month_str,
        }
    else:
        overview = {
            "available": False,
            "daily_cap_usd": micro_to_usd(daily_cap_m),
            "monthly_cap_usd": micro_to_usd(monthly_cap_m),
            "per_request_cap_usd": micro_to_usd(per_req_cap_m),
            "confirmed_tokens": None,
            "confirmed_paid_eq_usd": None,
            "actual_billed_usd": None,
            "active_reserved_usd": None,
            "uncertain_exposure_usd": None,
            "remaining_daily_usd": None,
            "remaining_monthly_usd": None,
            "unattributed_count": None,
            "today_utc": today_str,
            "month_utc": month_str,
        }

    # C. Companies & Research Cycles
    res_by_cycle: Dict[str, List[Dict[str, Any]]] = {}
    for r in res_rows:
        cid_k = r.get("cycle_id") or ""
        res_by_cycle.setdefault(cid_k, []).append(r)

    cycle_views: List[Dict[str, Any]] = []
    for cyc in cycles:
        cy_id = cyc["cycle_id"]
        cand_id = cyc["candidate_id"]
        cand_info = cand_map.get(cand_id, {})
        cap_m = int(cyc.get("authorized_cap_micro_usd") or BUDGET_LEVELS_MICRO_USD.get(cyc.get("budget_level") or "STANDARD", 10_000))
        conf_m = int(cyc.get("legacy_confirmed_micro_usd") or 0)
        act_m = 0
        unc_m = 0
        for r in res_by_cycle.get(cy_id, []):
            st = (r.get("status") or "").upper()
            if st == RESERVATION_CONFIRMED:
                conf_m += int(r.get("confirmed_micro_usd") or 0)
            elif st == RESERVATION_RESERVED:
                act_m += int(r.get("estimated_max_micro_usd") or 0)
            elif st in (RESERVATION_UNCERTAIN_USAGE, "UNCERTAIN"):
                unc_m += int(r.get("estimated_max_micro_usd") or 0)
        rem_m = max(0, cap_m - (conf_m + act_m + unc_m))
        cycle_views.append({
            "cycle_id": cy_id,
            "candidate_id": cand_id,
            "company_name": cand_info.get("company_name") or cand_id,
            "domain": cand_info.get("company_domain") or "UNKNOWN",
            "budget_level": cyc.get("budget_level") or "UNKNOWN",
            "status": cyc.get("status") or "UNKNOWN",
            "authorized_ceiling_usd": micro_to_usd(cap_m),
            "confirmed_usd": micro_to_usd(conf_m),
            "active_reserved_usd": micro_to_usd(act_m),
            "uncertain_exposure_usd": micro_to_usd(unc_m),
            "remaining_usd": micro_to_usd(rem_m),
        })

    # D. Discovery Runs
    disc_res_by_auth: Dict[str, List[Dict[str, Any]]] = {}
    for r in disc_rows:
        ak = r.get("authorization_id") or r.get("run_id") or ""
        disc_res_by_auth.setdefault(ak, []).append(r)

    discovery_views: List[Dict[str, Any]] = []
    for auth in disc_auths:
        aid = auth.get("authorization_id") or auth.get("run_id") or "UNKNOWN"
        cap_m = int(auth.get("authorized_micro_usd") or 0)
        conf_m = 0
        act_m = 0
        unc_m = 0
        for r in disc_res_by_auth.get(aid, []):
            st = (r.get("status") or "").upper()
            if st == "CONFIRMED":
                conf_m += int(r.get("confirmed_micro_usd") or 0)
            elif st == "RESERVED":
                act_m += int(r.get("estimated_max_micro_usd") or 0)
            elif st in ("UNCERTAIN", RESERVATION_UNCERTAIN_USAGE):
                unc_m += int(r.get("estimated_max_micro_usd") or 0)
        discovery_views.append({
            "run_id": aid,
            "provider_id": _norm_provider(auth.get("provider_id")),
            "model_id": auth.get("model_id") or "UNKNOWN",
            "authorized_usd": micro_to_usd(cap_m),
            "active_reserved_usd": micro_to_usd(act_m),
            "confirmed_usd": micro_to_usd(conf_m),
            "uncertain_exposure_usd": micro_to_usd(unc_m),
            "remaining_usd": micro_to_usd(max(0, cap_m - (conf_m + act_m + unc_m))),
        })

    # E. Attempt History (unified correlation view without double-counting)
    attempts: List[Dict[str, Any]] = []
    llm_by_id = {r.get("reservation_id"): r for r in llm_rows if r.get("reservation_id")}
    linked_global_ids: Set[str] = set()

    for r in res_rows:
        gid = r.get("global_reservation_id")
        if gid and gid in llm_by_id:
            linked_global_ids.add(gid)
        g_row = llm_by_id.get(gid) if gid else None
        attempts.append({
            "attempt_id": r.get("reservation_id"),
            "correlation_id": gid or r.get("attempt_key") or r.get("reservation_id"),
            "scope": "RESEARCH",
            "target": r.get("candidate_id") or "UNKNOWN",
            "provider_id": _norm_provider(r.get("provider")),
            "model_id": r.get("model") or "UNKNOWN",
            "transport": "openai_compatible" if _norm_provider(r.get("provider")) != "cohere" else "cohere_v2",
            "timestamp": r.get("created_at") or "",
            "status": r.get("status") or "UNKNOWN",
            "est_tokens": (
                (int(g_row["input_tokens_cap"] or 0) + int(g_row["output_tokens_cap"] or 0))
                if g_row
                else None
            ),
            "confirmed_tokens": (
                (int(r.get("confirmed_input_tokens") or 0) + int(r.get("confirmed_output_tokens") or 0))
                if r.get("confirmed_input_tokens") is not None or r.get("confirmed_output_tokens") is not None
                else None
            ),
            "reserved_usd": micro_to_usd(r.get("estimated_max_micro_usd")),
            "paid_equivalent_usd": micro_to_usd(r.get("confirmed_micro_usd")),
            "actual_billed_usd": None,
            "pricing_provenance": (g_row.get("pricing_version") if g_row else None) or "UNKNOWN",
            "error_classification": r.get("outcome_reason") or (g_row.get("failure_code") if g_row else None) or "-",
        })

    for r in disc_rows:
        gid = r.get("global_reservation_id")
        if gid and gid in llm_by_id:
            linked_global_ids.add(gid)
        g_row = llm_by_id.get(gid) if gid else None
        attempts.append({
            "attempt_id": r.get("reservation_id") or r.get("attempt_key"),
            "correlation_id": gid or r.get("reservation_id") or "UNKNOWN",
            "scope": "DISCOVERY",
            "target": r.get("authorization_id") or r.get("run_id") or "UNKNOWN",
            "provider_id": _norm_provider(r.get("provider_id")),
            "model_id": r.get("model_id") or "UNKNOWN",
            "transport": "openai_compatible",
            "timestamp": r.get("created_at") or "",
            "status": r.get("status") or "UNKNOWN",
            "est_tokens": None,
            "confirmed_tokens": (
                (int(r.get("confirmed_input_tokens") or 0) + int(r.get("confirmed_output_tokens") or 0))
                if r.get("confirmed_input_tokens") is not None
                else None
            ),
            "reserved_usd": micro_to_usd(r.get("estimated_max_micro_usd")),
            "paid_equivalent_usd": micro_to_usd(r.get("confirmed_micro_usd")),
            "actual_billed_usd": None,
            "pricing_provenance": (g_row.get("pricing_version") if g_row else None) or "UNKNOWN",
            "error_classification": r.get("outcome_reason") or "-",
        })

    for r in llm_rows:
        rid = r.get("reservation_id")
        if rid and rid in linked_global_ids:
            continue
        attempts.append({
            "attempt_id": rid,
            "correlation_id": r.get("request_id") or rid,
            "scope": "GLOBAL",
            "target": r.get("task_id") or "UNKNOWN",
            "provider_id": _norm_provider(r.get("provider_id")),
            "model_id": r.get("model") or "UNKNOWN",
            "transport": "openai_compatible" if _norm_provider(r.get("provider_id")) != "cohere" else "cohere_v2",
            "timestamp": r.get("created_at") or "",
            "status": r.get("status") or "UNKNOWN",
            "est_tokens": int(r.get("input_tokens_cap") or 0) + int(r.get("output_tokens_cap") or 0),
            "confirmed_tokens": (
                (int(r.get("reported_input_tokens") or 0) + int(r.get("reported_output_tokens") or 0))
                if r.get("reported_input_tokens") is not None or r.get("reported_output_tokens") is not None
                else None
            ),
            "reserved_usd": r.get("reserved_usd"),
            "paid_equivalent_usd": r.get("final_cost_usd") if (r.get("status") or "").upper() == "RECONCILED" else None,
            "actual_billed_usd": r.get("billable_cost_usd") if (r.get("spend_provenance") or "").upper() == "ACTUAL_BILLED" else None,
            "pricing_provenance": r.get("pricing_version") or "UNKNOWN",
            "error_classification": r.get("failure_code") or "-",
        })

    attempts.sort(key=lambda x: x.get("timestamp") or "", reverse=True)

    pf = (provider_filter or "").strip().lower()
    sf = (status_filter or "").strip().upper()
    scf = (scope_filter or "").strip().upper()
    filtered_attempts = [
        a for a in attempts
        if (not pf or a["provider_id"] == pf)
        and (not sf or a["status"].upper() == sf)
        and (not scf or a["scope"] == scf)
    ]

    safe_page_size = max(1, min(100, int(page_size)))
    total_attempts = len(filtered_attempts)
    total_pages = max(1, (total_attempts + safe_page_size - 1) // safe_page_size)
    safe_page = max(1, min(total_pages, int(page)))
    start = (safe_page - 1) * safe_page_size
    page_attempts = filtered_attempts[start : start + safe_page_size]

    return {
        "overview": overview,
        "providers": list(prov_summary["providers"].values()),
        "cycles": cycle_views,
        "discovery_runs": discovery_views,
        "attempts": page_attempts,
        "pagination": {
            "page": safe_page,
            "page_size": safe_page_size,
            "total_items": total_attempts,
            "total_pages": total_pages,
        },
        "filters": {"provider": pf, "status": sf, "scope": scf},
        "warnings": warnings,
        "stores": prov_summary["stores"],
    }
