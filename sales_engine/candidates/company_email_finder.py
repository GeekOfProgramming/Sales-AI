"""
sales_engine/candidates/company_email_finder.py
PHASE-02F-03C: Read-only Company & Email Lookup for Previously Sent Outreach.

Invariants:
- Strictly read-only (zero DB mutations).
- Prioritizes exact matches (recipient email, RFC Message-ID, canonical/historical domain).
- Never trusts INCORRECT_REJECTED domains as identity aliases.
- Returns multiple matches when identity is ambiguous; never auto-merges records.
- Deduplicates confirmed sent events across mailbox_messages, historical_sent_emails,
  and manual_outreach_log; never counts draft creation or draft export as sent.
- Unknown reply status remains explicitly "UNKNOWN" (never equated to "no reply").
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.research.domain_migration import DomainMigrationStore
from sales_engine.sending.review_store import ReviewStore
from sales_engine.sending.suppression_store import SuppressionStore


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1;",
            (table_name,),
        ).fetchone()
    )


def _table_cols(conn: sqlite3.Connection, table_name: str) -> Set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table_name});").fetchall()}


def _parse_json_list(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        if isinstance(val, list):
            return [str(x).strip() for x in val if str(x).strip()]
    except Exception:
        pass
    return [x.strip() for x in str(raw).split(",") if x.strip()]


def search_companies_and_emails(
    *,
    query: str,
    db_path: str | Path,
    limit: int = 50,
) -> Dict[str, Any]:
    """
    Read-only search across candidates, trusted aliases, contacts, synced sent/inbox
    mailbox messages, historical outreach/sent emails, and manual outreach logs.
    """
    q_raw = (query or "").strip()
    if not q_raw:
        return {"query": "", "results": [], "total": 0}

    q_low = q_raw.lower()
    like_q = f"%{q_low}%"
    db_str = str(db_path)

    conn = sqlite3.connect(db_str, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        dm_store = DomainMigrationStore(db_path=db_str) if _table_exists(conn, "candidate_domain_aliases") else None
        excl_store = ExcludedCompaniesStore(db_path=db_str) if _table_exists(conn, "excluded_companies") else None
        supp_store = SuppressionStore(review_store=ReviewStore(db_path=db_str)) if _table_exists(conn, "suppression_list") else None

        # Candidate match bucket: candidate_id -> {score, match_reasons, extra_emails}
        cand_hits: Dict[str, Dict[str, Any]] = {}
        unmatched_hits: List[Dict[str, Any]] = []

        def _add_cand_hit(cid: str, rank: int, reason: str, email_hint: Optional[str] = None) -> None:
            if not cid:
                return
            entry = cand_hits.setdefault(cid, {"rank": rank, "reasons": [], "emails": []})
            if rank < entry["rank"]:
                entry["rank"] = rank
            if reason not in entry["reasons"]:
                entry["reasons"].append(reason)
            if email_hint and email_hint.lower() not in [e.lower() for e in entry["emails"]]:
                entry["emails"].append(email_hint.lower())

        # 1. Trusted domain alias exact/substring match (NEVER INCORRECT_REJECTED)
        if dm_store is not None:
            resolved_cid, _ = dm_store.resolve_trusted_identity(q_low)
            if resolved_cid:
                _add_cand_hit(resolved_cid, 1, "trusted_domain_alias")
            elif "@" in q_low:
                dom_part = q_low.split("@", 1)[1].strip()
                res_dom_cid, _ = dm_store.resolve_trusted_identity(dom_part)
                if res_dom_cid:
                    _add_cand_hit(res_dom_cid, 2, "recipient_domain_alias", q_low)

        # 2. Candidate companies (exact ID/domain -> rank 1, name/domain substring -> rank 3)
        if _table_exists(conn, "candidate_companies"):
            c_rows = conn.execute(
                """
                SELECT candidate_id, company_name, company_domain
                FROM candidate_companies
                WHERE LOWER(candidate_id) = ?
                   OR LOWER(COALESCE(company_domain, '')) = ?
                   OR LOWER(COALESCE(company_name, '')) LIKE ?
                   OR LOWER(COALESCE(company_domain, '')) LIKE ?
                LIMIT 100;
                """,
                (q_low, q_low, like_q, like_q),
            ).fetchall()
            for r in c_rows:
                cid = str(r["candidate_id"])
                dom = (r["company_domain"] or "").strip().lower()
                if cid.lower() == q_low or dom == q_low:
                    _add_cand_hit(cid, 1, "exact_candidate_or_domain")
                else:
                    _add_cand_hit(cid, 3, "company_name_or_domain")

        # 3. Contacts (work_email exact -> rank 1; full_name / email substring -> rank 2/3)
        if _table_exists(conn, "contacts"):
            ct_cols = _table_cols(conn, "contacts")
            email_col = "work_email" if "work_email" in ct_cols else ("email" if "email" in ct_cols else None)
            name_col = "full_name" if "full_name" in ct_cols else ("contact_name" if "contact_name" in ct_cols else None)
            if email_col and "candidate_id" in ct_cols:
                conds = [f"LOWER(COALESCE({email_col}, '')) LIKE ?"]
                params: List[Any] = [like_q]
                if name_col:
                    conds.append(f"LOWER(COALESCE({name_col}, '')) LIKE ?")
                    params.append(like_q)
                for r in conn.execute(
                    f"SELECT candidate_id, {email_col} AS em FROM contacts WHERE {' OR '.join(conds)} LIMIT 100;",
                    tuple(params),
                ).fetchall():
                    em = (r["em"] or "").strip().lower()
                    _add_cand_hit(str(r["candidate_id"]), 1 if em == q_low else 2, "contact_match", em or None)

        def _resolve_domain_cid(dom_str: str) -> str:
            d = (dom_str or "").strip().lower()
            if not d:
                return ""
            if dm_store is not None:
                rc, _ = dm_store.resolve_trusted_identity(d)
                if rc:
                    return rc
            c_rows = conn.execute(
                "SELECT candidate_id FROM candidate_companies WHERE LOWER(company_domain) = ? LIMIT 2;",
                (d,),
            ).fetchall()
            if len(c_rows) == 1:
                return str(c_rows[0]["candidate_id"])
            return ""

        # 4. Synced Mailbox Messages (exact RFC Message-ID / recipient email / subject)
        if _table_exists(conn, "mailbox_messages"):
            mb_cols = _table_cols(conn, "mailbox_messages")
            if "rfc_message_id" in mb_cols and "to_addresses_json" in mb_cols:
                sel_mcid = ", matched_candidate_id" if "matched_candidate_id" in mb_cols else ""
                m_rows = conn.execute(
                    f"""
                    SELECT message_id, account_id, folder_role, rfc_message_id, from_address,
                           to_addresses_json, subject, date_utc{sel_mcid}
                    FROM mailbox_messages
                    WHERE LOWER(COALESCE(rfc_message_id, '')) = ?
                       OR LOWER(COALESCE(to_addresses_json, '')) LIKE ?
                       OR LOWER(COALESCE(from_address, '')) LIKE ?
                       OR LOWER(COALESCE(subject, '')) LIKE ?
                    LIMIT 100;
                    """,
                    (q_low, like_q, like_q, like_q),
                ).fetchall()
                for r in m_rows:
                    to_list = [e.lower() for e in _parse_json_list(r["to_addresses_json"])]
                    mcid = (r["matched_candidate_id"] or "").strip() if "matched_candidate_id" in mb_cols else ""
                    if not mcid:
                        for addr in to_list:
                            if "@" in addr:
                                rc = _resolve_domain_cid(addr.split("@", 1)[1])
                                if rc:
                                    mcid = rc
                                    break
                    is_exact = (r["rfc_message_id"] or "").strip().lower() == q_low or q_low in to_list
                    if mcid:
                        _add_cand_hit(mcid, 1 if is_exact else 2, "mailbox_message", to_list[0] if to_list else None)
                    elif r["folder_role"] == "sent":
                        unmatched_hits.append({
                            "company_name": to_list[0] if to_list else (r["subject"] or "Unmatched Sent Email"),
                            "candidate_id": None,
                            "matched_via": ["mailbox_sent_unmatched"],
                            "recipient_emails": to_list,
                            "first_confirmed_contact": r["date_utc"],
                            "last_confirmed_contact": r["date_utc"],
                            "confirmed_outreach_count": 1,
                            "sending_mailboxes": [r["from_address"]] if r["from_address"] else [],
                            "reply_status": "UNKNOWN",
                            "dnc_status": bool(supp_store and any(supp_store.is_suppressed(email=e) for e in to_list)),
                            "exclusion_status": False,
                            "evidence_sources": ["CONFIRMED_MAILBOX_SENT"],
                            "subjects": [r["subject"]] if r["subject"] else [],
                        })

        def _extract_hs_recipients(row: sqlite3.Row, hs_cols: Set[str]) -> List[str]:
            seen_r: Set[str] = set()
            out_r: List[str] = []
            if "recipient_emails_json" in hs_cols:
                for item in _parse_json_list(row["recipient_emails_json"]):
                    e = str(item or "").strip().lower()
                    if e and "@" in e and e not in seen_r:
                        seen_r.add(e)
                        out_r.append(e)
            for raw_col in ("to_address", "recipient_email"):
                if raw_col in hs_cols and row[raw_col]:
                    for part in str(row[raw_col]).replace(";", ",").split(","):
                        e = part.strip().lower()
                        if e and "@" in e and e not in seen_r:
                            seen_r.add(e)
                            out_r.append(e)
            return out_r

        # 5. Historical Sent Emails & Manual Outreach Logs
        if _table_exists(conn, "historical_sent_emails"):
            hs_cols = _table_cols(conn, "historical_sent_emails")
            sel_cols = ["id", "matched_candidate_id", "subject", "message_id", "sent_date"]
            for opt in ("to_address", "recipient_email", "recipient_emails_json", "from_address", "sender_email", "matched_company_name"):
                if opt in hs_cols:
                    sel_cols.append(opt)
            where_parts: List[str] = []
            where_params: List[Any] = []
            for like_col in ("to_address", "recipient_email", "recipient_emails_json", "matched_company_name", "from_address", "sender_email", "subject"):
                if like_col in hs_cols:
                    where_parts.append(f"LOWER(COALESCE({like_col}, '')) LIKE ?")
                    where_params.append(like_q)
            if "message_id" in hs_cols:
                where_parts.append("LOWER(COALESCE(message_id, '')) = ?")
                where_params.append(q_low)
            hs_rows = (
                conn.execute(
                    f"SELECT {', '.join(sel_cols)} FROM historical_sent_emails WHERE {' OR '.join(where_parts)} LIMIT 100;",
                    tuple(where_params),
                ).fetchall()
                if where_parts
                else []
            )
            for r in hs_rows:
                rec_list = _extract_hs_recipients(r, hs_cols)
                mcid = (r["matched_candidate_id"] or "").strip() if "matched_candidate_id" in hs_cols else ""
                if not mcid:
                    for em in rec_list:
                        if "@" in em:
                            mcid = _resolve_domain_cid(em.split("@", 1)[1])
                            if mcid:
                                break
                is_exact = (q_low in rec_list) or ((r["message_id"] or "").strip().lower() == q_low)
                from_val = (
                    r["from_address"] if "from_address" in hs_cols
                    else (r["sender_email"] if "sender_email" in hs_cols else None)
                )
                comp_name_val = r["matched_company_name"] if "matched_company_name" in hs_cols else None
                if mcid:
                    _add_cand_hit(mcid, 1 if is_exact else 2, "historical_sent_email", rec_list[0] if rec_list else None)
                    for em in rec_list:
                        if em not in cand_hits[mcid]["emails"]:
                            cand_hits[mcid]["emails"].append(em)
                else:
                    unmatched_hits.append({
                        "company_name": comp_name_val or (rec_list[0] if rec_list else None) or r["subject"] or "Unmatched Historical Email",
                        "candidate_id": None,
                        "matched_via": ["historical_sent_unmatched"],
                        "recipient_emails": rec_list,
                        "first_confirmed_contact": r["sent_date"],
                        "last_confirmed_contact": r["sent_date"],
                        "confirmed_outreach_count": 1,
                        "sending_mailboxes": [from_val] if from_val else [],
                        "reply_status": "UNKNOWN",
                        "dnc_status": bool(supp_store and any(supp_store.is_suppressed(email=e) for e in rec_list)),
                        "exclusion_status": False,
                        "evidence_sources": ["HISTORICAL_IMPORT"],
                        "subjects": [r["subject"]] if r["subject"] else [],
                    })

        if _table_exists(conn, "manual_outreach_log"):
            mo_cols = _table_cols(conn, "manual_outreach_log")
            if "candidate_id" in mo_cols and "recipient_email" in mo_cols:
                void_sql = " AND (is_voided IS NULL OR is_voided = 0)" if "is_voided" in mo_cols else ""
                conf_sql = " AND COALESCE(confirmed_sent_externally, 1) = 1" if "confirmed_sent_externally" in mo_cols else ""
                mo_rows = conn.execute(
                    f"""
                    SELECT candidate_id, recipient_email
                    FROM manual_outreach_log
                    WHERE 1=1{void_sql}{conf_sql}
                      AND (LOWER(COALESCE(recipient_email, '')) LIKE ?
                           OR LOWER(COALESCE(subject, '')) LIKE ?)
                    LIMIT 100;
                    """,
                    (like_q, like_q),
                ).fetchall()
                for r in mo_rows:
                    em = (r["recipient_email"] or "").strip().lower()
                    _add_cand_hit(str(r["candidate_id"]), 1 if em == q_low else 2, "manual_outreach_log", em or None)

        # Build deduplicated outreach summaries for each matched candidate
        results: List[Dict[str, Any]] = []
        sorted_cids = sorted(cand_hits.keys(), key=lambda c: (cand_hits[c]["rank"], c))[:limit]
        for cid in sorted_cids:
            crow = conn.execute(
                "SELECT candidate_id, company_name, company_domain, historical_contact_status FROM candidate_companies WHERE candidate_id = ?;",
                (cid,),
            ).fetchone()
            if not crow:
                continue
            cname = crow["company_name"] or cid
            cdom = (crow["company_domain"] or "").strip().lower()
            trusted_doms = dm_store.expand_trusted_domains(candidate_id=cid, domain=cdom) if dm_store else ([cdom] if cdom else [])

            # Deduplicate confirmed sent events across mailbox_messages, historical_sent_emails, manual_outreach_log
            # while treating undated/derived historical_outreach_events projections as supporting evidence only.
            dedup_keys: Set[str] = set()
            fallback_sigs: Set[str] = set()
            timestamps: List[str] = []
            senders: Set[str] = set()
            rec_emails: Set[str] = set(cand_hits[cid]["emails"])
            subjects: List[str] = []
            sources: Set[str] = set()
            reply_status = "UNKNOWN"

            def _norm_email(val: Optional[str]) -> str:
                s = (val or "").strip().lower()
                if "<" in s and ">" in s:
                    s = s.split("<", 1)[1].split(">", 1)[0].strip()
                return s

            def _record_event(msg_id: Optional[str], to_em: str, sent_ts: Optional[str], sender: Optional[str], subj: Optional[str], src_tag: str) -> None:
                mid_clean = (msg_id or "").strip().lower()
                sender_norm = _norm_email(sender)
                date_bkt = str(sent_ts or "")[:10]
                norm_subj = " ".join((subj or "").split()).lower()[:60]
                fb_sig = f"{sender_norm}|{to_em.lower()}|{date_bkt}|{norm_subj}" if (sender_norm and to_em and date_bkt) else ""
                if mid_clean and "@" in mid_clean:
                    key = f"mid:{mid_clean}"
                elif fb_sig and fb_sig in fallback_sigs:
                    key = fb_sig
                elif mid_clean:
                    key = f"hsid:{mid_clean}"
                else:
                    key = f"fb:{sender_norm}:{to_em.lower()}:{date_bkt}:{norm_subj}"
                if to_em:
                    rec_emails.add(to_em.lower())
                if sender_norm:
                    senders.add(sender_norm)
                if subj and subj not in subjects:
                    subjects.append(subj)
                sources.add(src_tag)
                if fb_sig:
                    fallback_sigs.add(fb_sig)
                if key not in dedup_keys:
                    dedup_keys.add(key)
                    if sent_ts:
                        timestamps.append(str(sent_ts))

            if _table_exists(conn, "mailbox_messages"):
                mb_cols = _table_cols(conn, "mailbox_messages")
                if "matched_candidate_id" in mb_cols:
                    mb_summary_rows = conn.execute(
                        "SELECT rfc_message_id, from_address, to_addresses_json, subject, date_utc, folder_role FROM mailbox_messages WHERE matched_candidate_id = ?;",
                        (cid,),
                    ).fetchall()
                elif trusted_doms:
                    dom_clauses = " OR ".join("LOWER(COALESCE(to_addresses_json, '')) LIKE ? OR LOWER(COALESCE(from_address, '')) LIKE ?" for _ in trusted_doms)
                    dom_params: List[Any] = []
                    for d in trusted_doms:
                        dom_params.extend([f"%@{d}%", f"%@{d}%"])
                    mb_summary_rows = conn.execute(
                        f"SELECT rfc_message_id, from_address, to_addresses_json, subject, date_utc, folder_role FROM mailbox_messages WHERE {dom_clauses} LIMIT 200;",
                        tuple(dom_params),
                    ).fetchall()
                else:
                    mb_summary_rows = []
                trusted_dom_set = set(trusted_doms)
                for mr in mb_summary_rows:
                    tos = [e.lower() for e in _parse_json_list(mr["to_addresses_json"])]
                    frm = (mr["from_address"] or "").strip().lower()
                    if "matched_candidate_id" not in mb_cols:
                        matched_dom = any("@" in a and a.split("@", 1)[1] in trusted_dom_set for a in (tos + ([frm] if frm else [])))
                        if not matched_dom:
                            continue
                    if mr["folder_role"] == "inbox":
                        reply_status = "REPLIED"
                        continue
                    if mr["folder_role"] == "sent":
                        _record_event(mr["rfc_message_id"], tos[0] if tos else "", mr["date_utc"], mr["from_address"], mr["subject"], "CONFIRMED_MAILBOX_SENT")

            if _table_exists(conn, "historical_sent_emails"):
                hs_cols = _table_cols(conn, "historical_sent_emails")
                sum_cols = ["message_id", "subject", "sent_date"]
                for opt in ("to_address", "recipient_email", "recipient_emails_json", "from_address", "sender_email"):
                    if opt in hs_cols:
                        sum_cols.append(opt)
                for hr in conn.execute(
                    f"SELECT {', '.join(sum_cols)} FROM historical_sent_emails WHERE matched_candidate_id = ?;",
                    (cid,),
                ).fetchall():
                    rec_list = _extract_hs_recipients(hr, hs_cols)
                    for em in rec_list:
                        rec_emails.add(em)
                    from_val = (
                        hr["from_address"] if "from_address" in hs_cols
                        else (hr["sender_email"] if "sender_email" in hs_cols else None)
                    )
                    _record_event(hr["message_id"], rec_list[0] if rec_list else "", hr["sent_date"], from_val, hr["subject"], "HISTORICAL_IMPORT")

            if _table_exists(conn, "historical_outreach_events"):
                for er in conn.execute(
                    "SELECT event_id, contact_email, contacted_at, reply_status FROM historical_outreach_events WHERE candidate_id = ?;",
                    (cid,),
                ).fetchall():
                    em_ev = (er["contact_email"] or "").strip().lower()
                    if em_ev:
                        rec_emails.add(em_ev)
                    if (er["reply_status"] or "").lower() in ("replied", "converted"):
                        reply_status = "REPLIED"
                    ev_id = str(er["event_id"] or "")
                    ev_ts = er["contacted_at"]
                    # Derived outreach projections (outreach:...) or undated rows are supporting evidence only
                    if not ev_ts or ev_id.startswith("outreach:"):
                        if not dedup_keys:
                            sources.add("HISTORICAL_PROJECTION")
                        continue
                    _record_event(None, em_ev, ev_ts, None, ev_id, "HISTORICAL_IMPORT")

            if _table_exists(conn, "manual_outreach_log"):
                mo_cols = _table_cols(conn, "manual_outreach_log")
                if "candidate_id" in mo_cols:
                    mo_sender_sel = "sender_email" if "sender_email" in mo_cols else "NULL AS sender_email"
                    mo_ts_sel = "sent_at" if "sent_at" in mo_cols else ("logged_at" if "logged_at" in mo_cols else "NULL")
                    mo_void_sql = " AND (is_voided IS NULL OR is_voided = 0)" if "is_voided" in mo_cols else ""
                    mo_conf_sql = " AND COALESCE(confirmed_sent_externally, 1) = 1" if "confirmed_sent_externally" in mo_cols else ""
                    for mor in conn.execute(
                        f"SELECT recipient_email, {mo_sender_sel}, subject, {mo_ts_sel} AS ts_val FROM manual_outreach_log WHERE candidate_id = ?{mo_void_sql}{mo_conf_sql};",
                        (cid,),
                    ).fetchall():
                        _record_event(None, mor["recipient_email"] or "", mor["ts_val"], mor["sender_email"], mor["subject"], "CONFIRMED_MANUAL_LOG")

            if (crow["historical_contact_status"] or "").lower() in ("replied", "converted"):
                reply_status = "REPLIED"

            timestamps_sorted = sorted(timestamps)
            dnc_flag = bool(
                supp_store
                and (
                    supp_store.is_suppressed(company_domain=cdom, candidate_id=cid)
                    or any(supp_store.is_suppressed(email=em, candidate_id=cid) for em in rec_emails)
                )
            )
            excl_flag = bool(
                excl_store
                and excl_store.is_company_excluded(candidate_id=cid, company_domain=cdom)
            )

            results.append({
                "company_name": cname,
                "candidate_id": cid,
                "canonical_domain": cdom,
                "trusted_domains": trusted_doms,
                "matched_via": cand_hits[cid]["reasons"],
                "recipient_emails": sorted(rec_emails),
                "first_confirmed_contact": timestamps_sorted[0] if timestamps_sorted else None,
                "last_confirmed_contact": timestamps_sorted[-1] if timestamps_sorted else None,
                "confirmed_outreach_count": len(dedup_keys),
                "count_certainty": "UNCERTAIN" if (not dedup_keys and "HISTORICAL_PROJECTION" in sources) else "CONFIRMED",
                "sending_mailboxes": sorted(senders),
                "reply_status": reply_status,
                "dnc_status": dnc_flag,
                "exclusion_status": excl_flag,
                "evidence_sources": sorted(sources),
                "subjects": subjects[:5],
            })

        results.extend(unmatched_hits[: max(0, limit - len(results))])
        return {"query": q_raw, "results": results[:limit], "total": len(results[:limit])}
    finally:
        conn.close()
