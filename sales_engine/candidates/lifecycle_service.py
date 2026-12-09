"""
Candidate Lifecycle Projection Service
Phase A: Human-Verified CRM Candidate Work Queue Lifecycle

Strict Invariants:
1. Separation of data dimensions:
   - Discovery status (new, researching, qualified, watchlist, rejected, known_company, suppressed)
   - ICP qualification (is_candidate_qualified_lead)
   - Research verification (OPERATOR_REVIEWED, EXTRACTED, Unverified, snapshot presence)
   - Historical communication evidence (contacted, replied, historical_outreach_events, sent_emails)
   - Operator lifecycle decision (APPROVED, REJECTED, DUPLICATE, NEEDS_RESEARCH, REOPENED, HISTORICAL_FINALIZED, NOT_REVIEWED)
   - Suppression / DNC (suppressed, DNC)
2. Authoritative queue categorization:
   - "active": Unfinished, non-qualified, uncontacted candidates, plus explicitly REOPENED candidates.
   - "new": Newly ingested, untouched candidates awaiting initial operator triage.
   - "needs_research": Candidates requiring company and website research.
   - "needs_verification": Candidates with research snapshots or lead register records awaiting verification.
   - "needs_correction": Candidates explicitly reopened or marked for correction.
   - "historical_pending": Candidates with historical communication awaiting operator reconciliation/finalization.
   - "all": Complete registry of all companies (archived and active).
   - "qualified": ICP-qualified candidates (live in Qualified Leads / Leads pipeline).
   - "archived_historical": Historical candidates finalized by operator.
   - "suppressed_rejected": Suppressed, rejected, duplicate, or watchlisted candidates.
3. Stable candidate IDs and deep links:
   - No records deleted, cloned, or recreated.
   - Historical suppression preserved regardless of queue.
"""

import hashlib
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from enum import Enum
from typing import Dict, Any, Optional, Set, List, Tuple
from dataclasses import dataclass


class CandidateQueueType(str, Enum):
    ACTIVE = "active"
    NEW = "new"
    NEEDS_RESEARCH = "needs_research"
    NEEDS_VERIFICATION = "needs_verification"
    NEEDS_CORRECTION = "needs_correction"
    HISTORICAL_PENDING = "historical_pending"
    ALL = "all"
    QUALIFIED = "qualified"
    ARCHIVED = "archived"
    ARCHIVED_HISTORICAL = "archived_historical"
    SUPPRESSED_REJECTED = "suppressed_rejected"


@dataclass
class CandidateLifecycleState:
    candidate_id: str
    company_name: str
    primary_queue: CandidateQueueType
    active_subqueue: Optional[CandidateQueueType]
    is_active_work: bool
    is_qualified_lead: bool
    is_historical_pending: bool
    is_historical_finalized: bool
    is_suppressed_or_rejected: bool
    is_reopened: bool
    actionable_next_step: str
    recommended_action_url: str
    is_archived: bool = False


def project_candidate_lifecycle(
    cand: Any,
    has_snapshot: bool = False,
    lead_register_status: Optional[str] = None,
    is_suppressed_domain: bool = False,
    is_excluded: bool = False,
    exclusion_reason: Optional[str] = None,
) -> CandidateLifecycleState:
    """
    Computes the authoritative lifecycle projection for a single candidate company.
    Enforces strict precedence:
    0. Excluded Companies Registry -> immediately removed from Active Work and Qualified Leads; placed in SUPPRESSED_REJECTED.
    1. Suppressed / Rejected / Watchlist / Duplicate -> separated from default work queues.
    2. Reopened / Needs Correction -> enters Active Work directly (only if not excluded/suppressed/rejected).
    3. Finalized Historical -> excluded from default Candidates list; visible in All Companies / Sent History.
    4. Historical Review Pending -> historical contact awaiting operator review/finalization.
    5. Qualified Lead -> moves to Qualified Leads pipeline.
    6. Active Work (subqueues: Needs Verification, Needs Research, New).
    """
    cid = (getattr(cand, "candidate_id", None) or getattr(cand, "company_id", None) or "").strip()
    dom = (getattr(cand, "company_domain", None) or getattr(cand, "domain", None) or "").strip()
    cname = getattr(cand, "company_name", None) or getattr(cand, "name", "") or "Unnamed Company"
    is_invalid_id = not bool(cid)
    
    # 1. Extract raw dimensional signals
    disc_status = str(getattr(cand, "discovery_status", "") or "").lower()
    if hasattr(getattr(cand, "discovery_status", None), "value"):
        disc_status = getattr(cand, "discovery_status").value.lower()

    qual_outcome = str(getattr(cand, "qualification_outcome", "") or "").lower()
    if hasattr(getattr(cand, "qualification_outcome", None), "value"):
        qual_outcome = getattr(cand, "qualification_outcome").value.lower()

    manual_dec = str(getattr(cand, "manual_review_decision", "") or "").upper()
    hist_status = str(getattr(cand, "historical_contact_status", "") or "").lower()
    prev_outreach = bool(getattr(cand, "previous_outreach_detected", False) or hist_status in ("contacted", "replied", "converted", "dnc"))
    is_suppressed = bool(getattr(cand, "suppressed", False) or is_suppressed_domain)
    is_archived = bool(getattr(cand, "archived_at", None))

    # 2. Check exclusion / suppression / rejected / watchlist / duplicate (ABSOLUTE SAFETY PRECEDENCE)
    is_rejected = qual_outcome == "reject" or disc_status == "rejected" or manual_dec == "REJECTED"
    is_watchlist = disc_status == "watchlist" or qual_outcome == "watchlist"
    is_duplicate = (disc_status == "known_company" or qual_outcome == "known_company" or manual_dec == "DUPLICATE") and not prev_outreach
    is_supp_or_rej = bool(is_invalid_id or is_excluded or is_suppressed or is_rejected or is_watchlist or is_duplicate)

    # 3. Check explicitly reopened status
    # If a company is excluded/suppressed/rejected/watchlist/duplicate, it CANNOT be placed in Active Work queue
    # for cold outreach. It stays suppressed/protected even if reopened for data correction.
    is_reopened = manual_dec in ("REOPENED", "NEEDS_CORRECTION")

    # 4. Check historical finalized vs historical review pending
    # A historical company is finalized ONLY if explicitly marked HISTORICAL_FINALIZED.
    # Note: Historical records take precedence over general known_company duplicate flag.
    is_historical_finalized = prev_outreach and (manual_dec in ("HISTORICAL_FINALIZED", "FINALIZED_HISTORICAL"))
    is_historical_pending = prev_outreach and not is_historical_finalized and not is_reopened and not is_archived and not is_supp_or_rej

    # 5. Check Research finalization & ICP qualification
    # Qualification alone, snapshots, crawls, AI analysis, or partial review do NOT complete Research.
    # Only an explicitly finalized Lead Register record (OPERATOR_REVIEWED / VERIFIED) removes the
    # candidate from the default Candidate Work Queue into Qualified Leads.
    lr_norm = (lead_register_status or "").strip()
    is_research_finalized = lr_norm in ("OPERATOR_REVIEWED", "VERIFIED")
    is_qualified = (
        not is_supp_or_rej
        and not is_archived
        and not is_reopened
        and not prev_outreach
        and is_research_finalized
        and (
            qual_outcome in ("qualified", "qualified_for_enrichment")
            or disc_status in ("qualified", "qualified_for_enrichment")
            or manual_dec == "APPROVED"
        )
    )

    # 6. Determine Primary Queue & Actionable Next Step
    # Exclusion / DNC / Suppression / Rejection / Archive ALWAYS takes precedence over active work or outreach eligibility.
    if is_archived:
        p_queue = CandidateQueueType.ARCHIVED
        sub_queue = None
        is_active = False
        reason_lbl = getattr(cand, "archive_reason", None) or "Operator Archived"
        next_step = f"Archived ({reason_lbl}) — excluded from active work, discovery, and outreach"
        next_url = f"/sales/candidates/{cid}" if cid else "/sales/candidates?queue=archived"
    elif is_supp_or_rej:
        p_queue = CandidateQueueType.SUPPRESSED_REJECTED
        sub_queue = None
        is_active = False
        if is_invalid_id:
            next_step = "Invalid candidate identity (missing ID) — quarantined from active queues"
            next_url = "/sales/candidates?queue=all"
        elif is_excluded:
            reason_lbl = exclusion_reason or "Operator Excluded"
            next_step = f"Excluded from pipeline ({reason_lbl}) — protected from outreach"
            next_url = f"/sales/excluded-companies"
        elif is_suppressed:
            if is_reopened:
                next_step = "Suppressed / Do Not Contact — protected from outreach (reopened for metadata correction only)"
            else:
                next_step = "Suppressed / Do Not Contact — protected from outreach"
            next_url = f"/sales/do-not-contact"
        elif is_watchlist:
            next_step = "Watchlisted for observation — paused from active pipeline"
            next_url = f"/sales/watchlist"
        elif is_duplicate:
            next_step = "Duplicate candidate — merged into known company profile"
            next_url = f"/sales/candidates/{cid}"
        else:
            next_step = "Rejected — candidate does not fit ICP criteria"
            next_url = f"/sales/candidates/{cid}"
    elif is_reopened:
        # Re-enters Active Work queue under Needs Correction (only if NOT suppressed/rejected)
        p_queue = CandidateQueueType.ACTIVE
        sub_queue = CandidateQueueType.NEEDS_CORRECTION
        is_active = True
        next_step = "Reopened for correction — review notes and update candidate profile"
        next_url = f"/sales/candidates/{cid}"
    elif is_historical_finalized:
        p_queue = CandidateQueueType.ARCHIVED_HISTORICAL
        sub_queue = None
        is_active = False
        next_step = "Historical communication finalized — archived in Sent History"
        next_url = f"/sales/sent"
    elif is_historical_pending:
        p_queue = CandidateQueueType.HISTORICAL_PENDING
        sub_queue = None
        is_active = False
        next_step = "Historical outreach detected — review past messages & finalize reconciliation"
        next_url = f"/sales/candidates/{cid}"
    elif is_qualified:
        # Triage complete; moves to Qualified Leads pipeline even if contact verification is pending
        p_queue = CandidateQueueType.QUALIFIED
        sub_queue = None
        is_active = False
        next_step = "ICP-qualified — verify contact liaison in Qualified Leads"
        # Deep link with clean domain or candidate_id
        target_param = dom if dom else cid
        next_url = f"/sales/leads?q={target_param}"
    else:
        # Active Work queue: new or unfinished candidates
        p_queue = CandidateQueueType.ACTIVE
        is_active = True

        # Determine subqueue for Active Work:
        if has_snapshot or lr_norm in ("EXTRACTED", "Unverified", "PARTIAL", "REVIEW_REQUIRED") or bool(lr_norm):
            sub_queue = CandidateQueueType.NEEDS_VERIFICATION
            next_step = "Research data available — review & finalize 13 fields in Company Research Review"
            next_url = f"/sales/candidates/{cid}/research"
        elif (
            qual_outcome in ("research_more", "qualified", "qualified_for_enrichment")
            or disc_status in ("researching", "qualified", "qualified_for_enrichment")
            or manual_dec in ("NEEDS_RESEARCH", "APPROVED")
        ):
            sub_queue = CandidateQueueType.NEEDS_RESEARCH
            next_step = "Research needed — conduct website analysis & finalize 13 fields"
            next_url = f"/sales/candidates/{cid}/research"
        else:
            sub_queue = CandidateQueueType.NEW
            next_step = "New candidate — evaluate ICP fit & initiate research"
            next_url = f"/sales/candidates/{cid}"

    return CandidateLifecycleState(
        candidate_id=cid,
        company_name=cname,
        primary_queue=p_queue,
        active_subqueue=sub_queue,
        is_active_work=is_active,
        is_qualified_lead=is_qualified,
        is_historical_pending=is_historical_pending,
        is_historical_finalized=is_historical_finalized,
        is_suppressed_or_rejected=is_supp_or_rej,
        is_reopened=is_reopened,
        actionable_next_step=next_step,
        recommended_action_url=next_url,
        is_archived=is_archived,
    )


class CandidateLifecycleService:
    """
    Lifecycle query and projection engine for the Candidate Work Queue.
    Operates on CandidateStore and LeadRegisterStore.
    """

    def __init__(self, store: Any, research_db_path: Optional[Path | str] = None):
        self.store = store
        self.research_db_path = Path(research_db_path) if research_db_path is not None else None

    def _resolve_research_cache_path(self) -> Optional[Path]:
        if self.research_db_path is not None:
            return self.research_db_path
        env_db = os.getenv("SALESAI_RESEARCH_CACHE_DB")
        if env_db:
            return Path(env_db)
        try:
            from sales_engine.research.research_store import DEFAULT_RESEARCH_DB_PATH
            return DEFAULT_RESEARCH_DB_PATH
        except Exception:
            return Path("data/research_snapshots/research_cache.sqlite3")

    def _read_research_cache_snapshots(self) -> Tuple[Set[str], Dict[str, str]]:
        snap_cids: Set[str] = set()
        snapshot_map: Dict[str, str] = {}
        cache_path = self._resolve_research_cache_path()
        if not cache_path or not cache_path.exists():
            return snap_cids, snapshot_map
        try:
            uri = f"file:{cache_path.resolve().as_posix()}?mode=ro"
            c_conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            c_conn.execute("PRAGMA query_only=ON;")
            for cr in c_conn.execute("SELECT candidate_id, snapshot_id FROM research_snapshots").fetchall():
                if cr[0]:
                    snap_cids.add(cr[0])
                    if cr[0] not in snapshot_map:
                        snapshot_map[cr[0]] = cr[1]
            c_conn.close()
        except Exception:
            pass
        return snap_cids, snapshot_map

    def get_candidate_lifecycle_state(self, candidate_id: str) -> Optional[CandidateLifecycleState]:
        cand = self.store.get_by_id(candidate_id)
        if not cand:
            return None

        has_snap = False
        lr_stat = None
        is_supp = False
        is_excl = False
        excl_reason = None

        def _has_table(conn, tbl: str) -> bool:
            r = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (tbl,)).fetchone()
            return bool(r)

        with self.store._get_connection() as conn:
            # Check research_snapshots (primary DB + active research cache DB)
            if _has_table(conn, "research_snapshots"):
                s_row = conn.execute("SELECT 1 FROM research_snapshots WHERE candidate_id = ? LIMIT 1", (candidate_id,)).fetchone()
                has_snap = bool(s_row)
            if not has_snap:
                rc_cids, _ = self._read_research_cache_snapshots()
                has_snap = candidate_id in rc_cids

            # Check lead_register_records
            if _has_table(conn, "lead_register_records"):
                lr_row = conn.execute("SELECT verification_status FROM lead_register_records WHERE candidate_id = ? LIMIT 1", (candidate_id,)).fetchone()
                if lr_row:
                    lr_stat = lr_row[0]

            # Check suppression
            if getattr(cand, "company_domain", None) and _has_table(conn, "suppression_list"):
                supp_row = conn.execute("SELECT 1 FROM suppression_list WHERE company_domain = ? LIMIT 1", (cand.company_domain.lower(),)).fetchone()
                is_supp = bool(supp_row)

            # Check excluded_companies
            if _has_table(conn, "excluded_companies"):
                # Check by candidate_id
                excl_row = conn.execute(
                    "SELECT exclusion_reason FROM excluded_companies WHERE candidate_id = ? AND exclusion_status = 'ACTIVE' LIMIT 1",
                    (candidate_id,)
                ).fetchone()
                # Check by canonical_domain if available
                if not excl_row and getattr(cand, "company_domain", None):
                    excl_row = conn.execute(
                        "SELECT exclusion_reason FROM excluded_companies WHERE LOWER(canonical_domain) = ? AND exclusion_status = 'ACTIVE' LIMIT 1",
                        (cand.company_domain.strip().lower(),)
                    ).fetchone()
                # Check by company_name only for legacy exclusions lacking canonical_domain
                if not excl_row and getattr(cand, "company_name", None):
                    excl_row = conn.execute(
                        "SELECT exclusion_reason FROM excluded_companies WHERE LOWER(TRIM(company_name)) = ? AND (canonical_domain IS NULL OR TRIM(canonical_domain) = '') AND exclusion_status = 'ACTIVE' LIMIT 1",
                        (cand.company_name.strip().lower(),)
                    ).fetchone()
                if excl_row:
                    is_excl = True
                    excl_reason = excl_row[0]

        return project_candidate_lifecycle(
            cand=cand,
            has_snapshot=has_snap,
            lead_register_status=lr_stat,
            is_suppressed_domain=is_supp,
            is_excluded=is_excl,
            exclusion_reason=excl_reason,
        )

    def load_lifecycle_context(self) -> Dict[str, Any]:
        """
        Single bulk load of all cross-table lifecycle signals (zero N+1 queries).
        Used identically by compute_queue_counts() and Candidate Work Queue tables.
        """
        snap_cids: Set[str] = set()
        snapshot_map: Dict[str, str] = {}
        lr_map: Dict[str, str] = {}
        contact_map: Dict[str, Tuple[int, int]] = {}
        supp_domains: Set[str] = set()
        excl_cids: Dict[str, Any] = {}
        excl_domains: Dict[str, Any] = {}
        excl_names: Dict[str, Any] = {}

        def _has_table(conn, tbl: str) -> bool:
            r = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (tbl,)).fetchone()
            return bool(r)

        with self.store._get_connection() as conn:
            if _has_table(conn, "research_snapshots"):
                for r in conn.execute("SELECT candidate_id, snapshot_id FROM research_snapshots").fetchall():
                    if r[0]:
                        snap_cids.add(r[0])
                        if r[0] not in snapshot_map:
                            snapshot_map[r[0]] = r[1]
            if _has_table(conn, "lead_register_records"):
                lr_map = dict(conn.execute("SELECT candidate_id, verification_status FROM lead_register_records").fetchall())
            if _has_table(conn, "candidate_contacts"):
                for cr in conn.execute("SELECT candidate_id, COUNT(*), SUM(CASE WHEN email_status = 'verified' THEN 1 ELSE 0 END) FROM candidate_contacts GROUP BY candidate_id").fetchall():
                    contact_map[cr[0]] = (cr[1] or 0, cr[2] or 0)
            if _has_table(conn, "suppression_list"):
                supp_domains = set(r[0].strip().lower() for r in conn.execute("SELECT company_domain FROM suppression_list WHERE company_domain IS NOT NULL").fetchall() if r[0])
            if _has_table(conn, "excluded_companies"):
                for r in conn.execute("SELECT candidate_id, canonical_domain, company_name, exclusion_reason FROM excluded_companies WHERE exclusion_status = 'ACTIVE'").fetchall():
                    if r[0]:
                        excl_cids[r[0]] = r[3]
                    if r[1]:
                        excl_domains[r[1].strip().lower()] = r[3]
                    elif r[2]:
                        excl_names[r[2].strip().lower()] = r[3]

        rc_cids, rc_map = self._read_research_cache_snapshots()
        snap_cids |= rc_cids
        for k, v in rc_map.items():
            if k not in snapshot_map:
                snapshot_map[k] = v

        return {
            "snap_cids": snap_cids,
            "snapshot_map": snapshot_map,
            "lr_map": lr_map,
            "contact_map": contact_map,
            "supp_domains": supp_domains,
            "excl_cids": excl_cids,
            "excl_domains": excl_domains,
            "excl_names": excl_names,
        }

    def project_all_candidates(self) -> Tuple[List[Tuple[Any, CandidateLifecycleState]], Dict[str, Any], Dict[str, int]]:
        """
        Authoritative single-pass projection for both queue counts and queue tables.
        Guarantees counter == unfiltered table membership across all queues.
        """
        all_cands = self.store.list_candidates()
        ctx = self.load_lifecycle_context()
        snap_cids = ctx["snap_cids"]
        lr_map = ctx["lr_map"]
        supp_domains = ctx["supp_domains"]
        excl_cids = ctx["excl_cids"]
        excl_domains = ctx["excl_domains"]
        excl_names = ctx["excl_names"]

        counts = {
            "active": 0,
            "new": 0,
            "needs_research": 0,
            "needs_verification": 0,
            "needs_correction": 0,
            "historical_pending": 0,
            "all": len(all_cands),
            "qualified": 0,
            "archived": 0,
            "archived_historical": 0,
            "suppressed_rejected": 0,
        }
        projected: List[Tuple[Any, CandidateLifecycleState]] = []

        for c in all_cands:
            cid = (getattr(c, "candidate_id", "") or "").strip()
            dom = (getattr(c, "company_domain", "") or "").strip().lower()
            cname_norm = (getattr(c, "company_name", "") or getattr(c, "name", "") or "").strip().lower()
            is_supp = dom in supp_domains if dom else False
            has_snap = cid in snap_cids
            lr_stat = lr_map.get(cid)

            is_excl = False
            excl_reason = None
            if cid and cid in excl_cids:
                is_excl = True
                excl_reason = excl_cids[cid]
            elif dom and dom in excl_domains:
                is_excl = True
                excl_reason = excl_domains[dom]
            elif cname_norm and cname_norm in excl_names:
                is_excl = True
                excl_reason = excl_names[cname_norm]

            state = project_candidate_lifecycle(
                cand=c,
                has_snapshot=has_snap,
                lead_register_status=lr_stat,
                is_suppressed_domain=is_supp,
                is_excluded=is_excl,
                exclusion_reason=excl_reason,
            )
            projected.append((c, state))

            if state.is_active_work:
                counts["active"] += 1
                if state.active_subqueue == CandidateQueueType.NEW:
                    counts["new"] += 1
                elif state.active_subqueue == CandidateQueueType.NEEDS_RESEARCH:
                    counts["needs_research"] += 1
                elif state.active_subqueue == CandidateQueueType.NEEDS_VERIFICATION:
                    counts["needs_verification"] += 1
                elif state.active_subqueue == CandidateQueueType.NEEDS_CORRECTION:
                    counts["needs_correction"] += 1
            elif state.primary_queue == CandidateQueueType.HISTORICAL_PENDING:
                counts["historical_pending"] += 1
            elif state.primary_queue == CandidateQueueType.QUALIFIED:
                counts["qualified"] += 1
            elif state.primary_queue == CandidateQueueType.ARCHIVED:
                counts["archived"] += 1
            elif state.primary_queue == CandidateQueueType.ARCHIVED_HISTORICAL:
                counts["archived_historical"] += 1
            elif state.primary_queue == CandidateQueueType.SUPPRESSED_REJECTED:
                counts["suppressed_rejected"] += 1

        return projected, ctx, counts

    def compute_queue_counts(self) -> Dict[str, int]:
        """Computes accurate counts across all lifecycle queues without fixed-size truncation."""
        _, _, counts = self.project_all_candidates()
        return counts


def identify_invalid_records(store: Any) -> List[Dict[str, Any]]:
    """
    Identify candidate records with verifiable data-integrity issues using rowid
    as an unambiguous administrative reference. Never auto-rewrites or deletes.
    """
    invalid: List[Dict[str, Any]] = []
    with store._get_connection() as conn:
        rows = conn.execute(
            """
            SELECT rowid, candidate_id, company_name, company_domain,
                   discovery_status, archived_at
            FROM candidate_companies
            ORDER BY rowid ASC;
            """
        ).fetchall()

    for r in rows:
        rowid = r["rowid"]
        cid = (r["candidate_id"] or "").strip()
        cname = r["company_name"] or ""
        dom = (r["company_domain"] or "").strip().lower()
        reasons: List[str] = []

        if not cid:
            reasons.append("empty_candidate_id")
        if cid.startswith("cand:domain:") and dom:
            cid_dom = cid[len("cand:domain:"):].strip().lower()
            if cid_dom != dom:
                reasons.append(f"domain_id_mismatch:{cid_dom}!={dom}")
        if "http://" in dom or "https://" in dom or cid.startswith("cand:domain:https"):
            reasons.append("malformed_url_domain")
        if len(cname) > 200 or "\n" in cname:
            reasons.append("oversized_or_multiline_name")
        if dom in ("testcompany.it", "synthetic-test.it") or dom.startswith(("c1-", "c2-", "supp-")):
            reasons.append("synthetic_fixture_domain")

        if reasons:
            fp = hashlib.sha256(f"{rowid}:{cid}:{dom}:{cname}".encode("utf-8")).hexdigest()[:12]
            invalid.append(
                {
                    "record_ref": f"rowid:{rowid}",
                    "record_fingerprint": fp,
                    "rowid": rowid,
                    "candidate_id": cid,
                    "company_name": cname[:120],
                    "company_domain": dom,
                    "archived_at": r["archived_at"],
                    "criteria": reasons,
                }
            )
    return invalid


def preview_historical_reconciliation(store: Any) -> Dict[str, Any]:
    """
    Read-only historical reconciliation preview (Mission 5).
    Separates:
    - eligible_historical_reconciliation (valid ID, non-restricted, non-archived, direct sent/manual evidence)
    - operator_review_required (events/status-only or contradictory evidence)
    - restricted_or_invalid (excluded, suppressed/DNC, archived, or invalid ID)
    - already_finalized (HISTORICAL_FINALIZED)
    Produces deterministic preview_hash for stale-preview rejection in batch confirmation.
    """
    svc = CandidateLifecycleService(store)
    projected, ctx, _ = svc.project_all_candidates()

    sent_cids: Set[str] = set()
    manual_cids: Set[str] = set()
    with store._get_connection() as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='historical_sent_emails' LIMIT 1").fetchone():
            sent_cids = {r[0] for r in conn.execute("SELECT DISTINCT matched_candidate_id FROM historical_sent_emails WHERE matched_candidate_id IS NOT NULL").fetchall()}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_outreach_log' LIMIT 1").fetchone():
            manual_cids = {r[0] for r in conn.execute("SELECT DISTINCT candidate_id FROM manual_outreach_log WHERE candidate_id IS NOT NULL AND COALESCE(is_voided, 0) = 0").fetchall()}

    eligible: List[Dict[str, Any]] = []
    operator_review: List[Dict[str, Any]] = []
    restricted_or_invalid: List[Dict[str, Any]] = []
    already_finalized: List[Dict[str, Any]] = []

    for c, state in projected:
        cid = (getattr(c, "candidate_id", "") or "").strip()
        hstat = (getattr(c, "historical_contact_status", "") or "").lower()
        mdec = (getattr(c, "manual_review_decision", "") or "").upper()
        prev = bool(getattr(c, "previous_outreach_detected", False) or hstat in ("contacted", "replied", "converted", "dnc"))
        if not prev:
            continue

        item = {
            "candidate_id": cid,
            "company_name": getattr(c, "company_name", "") or "Unnamed Company",
            "historical_contact_status": hstat,
            "manual_review_decision": mdec,
            "has_sent_email_match": cid in sent_cids,
            "has_manual_outreach_log": cid in manual_cids,
            "lead_register_status": ctx["lr_map"].get(cid),
        }
        if state.is_historical_finalized:
            already_finalized.append(item)
        elif state.is_suppressed_or_rejected or state.is_archived or not cid:
            restricted_or_invalid.append(item)
        elif state.primary_queue == CandidateQueueType.HISTORICAL_PENDING:
            if hstat == "dnc":
                restricted_or_invalid.append(item)
            elif cid in sent_cids or cid in manual_cids:
                eligible.append(item)
            else:
                operator_review.append(item)

    all_sig_parts = [
        f"E:{x['candidate_id']}:{x['historical_contact_status']}:{int(x['has_sent_email_match'])}:{int(x['has_manual_outreach_log'])}"
        for x in sorted(eligible, key=lambda d: d["candidate_id"])
    ] + [
        f"O:{x['candidate_id']}:{x['historical_contact_status']}"
        for x in sorted(operator_review, key=lambda d: d["candidate_id"])
    ] + [
        f"R:{x['candidate_id']}:{x['historical_contact_status']}"
        for x in sorted(restricted_or_invalid, key=lambda d: d["candidate_id"])
    ] + [
        f"F:{x['candidate_id']}"
        for x in sorted(already_finalized, key=lambda d: d["candidate_id"])
    ]
    preview_hash = hashlib.sha256("|".join(all_sig_parts).encode("utf-8")).hexdigest()

    return {
        "preview_hash": preview_hash,
        "eligible_count": len(eligible),
        "operator_review_required_count": len(operator_review),
        "restricted_or_invalid_count": len(restricted_or_invalid),
        "already_finalized_count": len(already_finalized),
        # Backward-compatible keys
        "eligible_direct_evidence_count": len(eligible),
        "needs_operator_review_count": len(operator_review),
        "eligible_direct_evidence": eligible,
        "needs_operator_review": operator_review,
        "restricted_or_invalid": restricted_or_invalid,
        "already_finalized": already_finalized,
    }


def confirm_historical_reconciliation_batch(
    store: Any,
    *,
    preview_hash: str,
    selected_candidate_ids: List[str],
    operator_id: str,
    reason: str,
) -> Dict[str, Any]:
    """
    Authenticated, explicit operator-confirmed historical batch finalization.
    Revalidates preview_hash and eligibility before writing; rejects stale previews
    and unpreviewed records; transitions ONLY eligible selected records to
    HISTORICAL_FINALIZED while preserving contacted/replied, research, approved
    fields, DNC/exclusion, and audit history.
    """
    if not operator_id or not operator_id.strip():
        raise ValueError("Authenticated operator_id is required.")
    if not reason or not reason.strip():
        raise ValueError("Explicit reason is required.")
    if not preview_hash or not preview_hash.strip():
        raise ValueError("Missing preview_hash.")

    fresh_preview = preview_historical_reconciliation(store)
    if fresh_preview["preview_hash"] != preview_hash.strip():
        return {
            "accepted": False,
            "error": "Stale or modified historical reconciliation preview; refresh preview before confirming.",
            "batch_id": None,
            "finalized_count": 0,
        }

    eligible_cids = {item["candidate_id"] for item in fresh_preview["eligible_direct_evidence"]}
    requested = [cid.strip() for cid in selected_candidate_ids if cid and cid.strip()]
    unapproved = [cid for cid in requested if cid not in eligible_cids]
    if unapproved:
        return {
            "accepted": False,
            "error": f"Selection contains ineligible or unpreviewed candidate(s): {unapproved[:5]}",
            "batch_id": None,
            "finalized_count": 0,
        }

    if not requested:
        return {
            "accepted": False,
            "error": "No eligible candidates selected.",
            "batch_id": None,
            "finalized_count": 0,
        }

    now_iso = datetime.now(timezone.utc).isoformat()
    batch_id = f"hbatch_{uuid.uuid4().hex[:12]}"
    with store._get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            finalized: List[str] = []
            for cid in dict.fromkeys(requested):
                cur = conn.execute(
                    """
                    UPDATE candidate_companies
                    SET manual_review_decision = 'HISTORICAL_FINALIZED',
                        manual_reviewed_at = ?,
                        manual_reviewed_by = ?,
                        manual_review_notes = ?,
                        cold_outreach_allowed = 0
                    WHERE candidate_id = ?
                      AND archived_at IS NULL
                      AND COALESCE(suppressed, 0) = 0
                      AND COALESCE(UPPER(manual_review_decision), '') NOT IN ('HISTORICAL_FINALIZED', 'FINALIZED_HISTORICAL')
                    """,
                    (now_iso, operator_id.strip(), f"[{batch_id}] {reason.strip()}", cid),
                )
                if cur.rowcount == 1:
                    finalized.append(cid)
            conn.execute(
                """
                INSERT INTO historical_reconciliation_batches (
                    batch_id, preview_hash, operator_id, reason,
                    affected_count, affected_cids_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (batch_id, preview_hash.strip(), operator_id.strip(), reason.strip(), len(finalized), json.dumps(finalized), now_iso),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {
        "accepted": True,
        "error": None,
        "batch_id": batch_id,
        "finalized_count": len(finalized),
        "finalized_candidate_ids": finalized,
    }
