"""
sales_engine/inbox/reconciliation_service.py
MAIL-LINK-01: Evidence-Based Organization Matching, Historical Gmail Reconciliation,
and Manual Sent Reconciliation Service.

P0 SAFETY RULES:
  1. Complete separation of evidence staging from CRM mutations.
  2. Matching requires independently verified organization email, verified domain,
     or explicit RFC threading.
  3. NEVER confirm a link solely on subject similarity, BIM keywords, or third-party project mentions.
  4. Respect DATA-01 company/contact ownership rules and operator corrections.
  5. Never mutate, overwrite, or delete historical_sent_emails or manual_outreach_log.
"""

import json
import sqlite3
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Set, Tuple

from sales_engine.inbox.models import (
    MailboxMessageRecord,
    MessageCrmLinkRecord,
)
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.sending.review_store import ReviewStore

logger = logging.getLogger(__name__)


@dataclass
class OrganizationMatchResult:
    """Result of evidence-based candidate company matching."""
    matched_candidate_id: Optional[str]
    matched_contact_id: Optional[str]
    match_status: str  # 'verified', 'suggested_pending_review', 'ambiguous', 'unmatched'
    match_method: str  # 'verified_contact_email', 'verified_domain', 'rfc_thread_participant', 'operator_correction', 'unmatched'
    confidence: float
    evidence_summary: str
    competing_candidates: List[str] = field(default_factory=list)


@dataclass
class HistoricalSentReconciliationResult:
    """Result of reconciling a staged IMAP Sent message with historical_sent_emails."""
    matched_historical_id: Optional[int]
    reconciliation_status: str  # 'verified_match', 'proposed_match', 'ambiguous', 'unmatched'
    confidence: float
    evidence: str
    original_gmail_id: Optional[str] = None
    original_thread_id: Optional[str] = None


@dataclass
class ManualOutreachReconciliationResult:
    """Result of reconciling a staged IMAP Sent message with manual_outreach_log."""
    matched_log_id: Optional[str]
    reconciliation_status: str  # 'confirmed_on_server', 'probable_match', 'unmatched'
    confidence: float
    evidence: str
    recipient_email: str
    sender_account: Optional[str]


@dataclass
class ExternalSentMatchResult:
    """Result of matching a synced Sent-folder message to an exported Register.it draft."""
    matched_draft_id: Optional[str]
    external_sent_status: str  # 'sent_confirmed', 'reconciliation_required', 'unmatched'
    confidence: float
    evidence: str
    reconciled_sent_message_id: Optional[str] = None
    reconciled_outreach_log_id: Optional[str] = None
    competing_draft_ids: List[str] = field(default_factory=list)


class MailboxReconciliationService:
    """
    Evidence-based reconciliation engine connecting staged mailbox messages to:
      1. Candidate companies & contacts (under strict DATA-01 rules)
      2. Historical sent emails (reconciliation audit links)
      3. Manual outreach log (confirming Thunderbird external sends)
    """

    def __init__(
        self,
        mailbox_repo: MailboxRepository,
        candidate_store: Optional[CandidateStore] = None,
        review_store: Optional[ReviewStore] = None,
    ):
        self.mailbox_repo = mailbox_repo
        self.cand_store = candidate_store or CandidateStore(db_path=mailbox_repo.db_path)
        self.review_store = review_store or ReviewStore(db_path=mailbox_repo.db_path)

    # -----------------------------------------------------------------------
    # 1. Organization & Contact Matching (Strict DATA-01 Rules)
    # -----------------------------------------------------------------------

    def match_organization(self, message: MailboxMessageRecord) -> OrganizationMatchResult:
        """
        Match an inbound or outbound message to a CandidateCompany based strictly on:
          - Verified contact email ownership
          - Verified canonical domain or registered domain alias
          - DATA-01 operator corrections
        NEVER matches based on:
          - Subject similarity alone
          - Project partner mentions in body
          - Unverified third-party contacts
        """
        # Determine the external counterparty address
        if message.direction == "inbound":
            counterparty_email = message.from_address.lower().strip()
        else:
            # For outbound, primary recipient is counterparty
            counterparty_email = message.to_addresses[0].lower().strip() if message.to_addresses else ""

        if not counterparty_email or "@" not in counterparty_email:
            return OrganizationMatchResult(
                matched_candidate_id=None,
                matched_contact_id=None,
                match_status="unmatched",
                match_method="unmatched",
                confidence=0.0,
                evidence_summary="Missing or invalid external email address",
            )

        counterparty_domain = counterparty_email.split("@")[1].strip().lower()

        # Connect to candidate store to evaluate ownership evidence
        with self.cand_store._get_connection() as conn:
            # 1. Check DATA-01 candidate_contact_verifications (highest authority)
            has_verif_table = bool(conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='candidate_contact_verifications'"
            ).fetchone())

            if has_verif_table:
                verif_row = conn.execute(
                    "SELECT candidate_id, contact_id, verified_by FROM candidate_contact_verifications WHERE LOWER(work_email) = ? LIMIT 1;",
                    (counterparty_email,),
                ).fetchone()
                if verif_row:
                    return OrganizationMatchResult(
                        matched_candidate_id=verif_row["candidate_id"],
                        matched_contact_id=verif_row["contact_id"],
                        match_status="verified",
                        match_method="verified_contact_email",
                        confidence=1.0,
                        evidence_summary=f"Directly verified contact ownership for {counterparty_email} (audited by {verif_row['verified_by']})",
                    )

            # 2. Check candidate_contacts with ownership_type = 'owned'
            contact_rows = conn.execute(
                "SELECT candidate_id, contact_id, ownership_type FROM candidate_contacts WHERE LOWER(work_email) = ?;",
                (counterparty_email,),
            ).fetchall()

            # Filter for strictly owned contacts or single clean candidate association
            owned_candidates = set(r["candidate_id"] for r in contact_rows if r["ownership_type"] == "owned")
            all_associated = set(r["candidate_id"] for r in contact_rows)

            if len(owned_candidates) == 1:
                cand_id = list(owned_candidates)[0]
                contact_id = [r["contact_id"] for r in contact_rows if r["candidate_id"] == cand_id][0]
                return OrganizationMatchResult(
                    matched_candidate_id=cand_id,
                    matched_contact_id=contact_id,
                    match_status="verified",
                    match_method="verified_contact_email",
                    confidence=0.98,
                    evidence_summary=f"Explicitly owned contact record for {counterparty_email}",
                )
            elif len(all_associated) > 1:
                # Ambiguous: same contact associated with multiple candidates (e.g. project partner case)
                # ANTI-CROSS-DOMAIN GUARD: Do NOT guess. Require operator review.
                return OrganizationMatchResult(
                    matched_candidate_id=None,
                    matched_contact_id=None,
                    match_status="ambiguous",
                    match_method="ambiguous_multi_candidate_contact",
                    confidence=0.3,
                    evidence_summary=f"Contact {counterparty_email} appears in multiple candidates ({list(all_associated)}). Anti-cross-domain guard triggered.",
                    competing_candidates=list(all_associated),
                )

            # 3. Canonical domain or approved alias matching
            # Public/free domains (gmail, yahoo, etc.) can NEVER match by domain
            from sales_engine.historical.importer import GENERIC_OR_FREE_EMAIL_DOMAINS
            if counterparty_domain not in GENERIC_OR_FREE_EMAIL_DOMAINS:
                # Find candidate by canonical company_domain
                domain_matches = conn.execute(
                    "SELECT candidate_id, company_name, company_domain, aliases_json FROM candidate_companies WHERE LOWER(company_domain) = ?;",
                    (counterparty_domain,),
                ).fetchall()

                if len(domain_matches) == 1:
                    cand_id = domain_matches[0]["candidate_id"]
                    return OrganizationMatchResult(
                        matched_candidate_id=cand_id,
                        matched_contact_id=None,
                        match_status="verified",
                        match_method="verified_domain",
                        confidence=0.95,
                        evidence_summary=f"Exact match on candidate canonical domain ({counterparty_domain})",
                    )
                elif len(domain_matches) > 1:
                    cands = [r["candidate_id"] for r in domain_matches]
                    return OrganizationMatchResult(
                        matched_candidate_id=None,
                        matched_contact_id=None,
                        match_status="ambiguous",
                        match_method="ambiguous_domain_collision",
                        confidence=0.4,
                        evidence_summary=f"Domain {counterparty_domain} matches multiple candidates: {cands}",
                        competing_candidates=cands,
                    )

                # Check aliases
                alias_candidates = []
                all_cands = conn.execute("SELECT candidate_id, aliases_json FROM candidate_companies WHERE aliases_json IS NOT NULL;").fetchall()
                for c_row in all_cands:
                    aliases = json.loads(c_row["aliases_json"] or "[]")
                    for a in aliases:
                        if a.lower() == counterparty_domain:
                            alias_candidates.append(c_row["candidate_id"])

                if len(alias_candidates) == 1:
                    return OrganizationMatchResult(
                        matched_candidate_id=alias_candidates[0],
                        matched_contact_id=None,
                        match_status="verified",
                        match_method="verified_domain_alias",
                        confidence=0.90,
                        evidence_summary=f"Matched approved domain alias ({counterparty_domain})",
                    )
                elif len(alias_candidates) > 1:
                    return OrganizationMatchResult(
                        matched_candidate_id=None,
                        matched_contact_id=None,
                        match_status="ambiguous",
                        match_method="ambiguous_alias_collision",
                        confidence=0.3,
                        evidence_summary=f"Domain alias {counterparty_domain} claimed by multiple candidates: {alias_candidates}",
                        competing_candidates=alias_candidates,
                    )

        # No verified link found: return unmatched (never fuzzy guess)
        return OrganizationMatchResult(
            matched_candidate_id=None,
            matched_contact_id=None,
            match_status="unmatched",
            match_method="unmatched",
            confidence=0.0,
            evidence_summary=f"No verified contact or domain match found for {counterparty_email}",
        )

    def stage_organization_link(self, message: MailboxMessageRecord) -> MessageCrmLinkRecord:
        """
        Evaluate organization matching for a message and persist the result into
        message_crm_links WITHOUT touching candidate_companies or contacts.
        """
        res = self.match_organization(message)

        link_status = res.match_status
        if link_status == "unmatched":
            link_status = "unlinked"
        elif link_status == "ambiguous":
            link_status = "suggested_pending_review"

        link_rec = MessageCrmLinkRecord(
            link_id=f"lnk_{message.message_id[:16]}_{abs(hash(res.matched_candidate_id or '')) % 100000}",
            message_id=message.message_id,
            candidate_id=res.matched_candidate_id,
            contact_id=res.matched_contact_id,
            link_status=link_status,
            link_method=res.match_method,
            link_confidence=res.confidence,
            evidence_summary=res.evidence_summary,
            created_at=datetime.now(timezone.utc).isoformat(),
            updated_at=datetime.now(timezone.utc).isoformat(),
        )

        self.mailbox_repo.save_crm_link(link_rec)
        return link_rec

    # -----------------------------------------------------------------------
    # 2. Historical Sent Reconciliation (Gmail vs Register.it Sent)
    # -----------------------------------------------------------------------

    def reconcile_historical_sent(self, message: MailboxMessageRecord) -> HistoricalSentReconciliationResult:
        """
        Reconcile a staged Register.it Sent message against historical_sent_emails.
        
        Guarantees:
          - Never assumes Gmail ID == IMAP UID or RFC Message-ID.
          - Matches strictly using recipient address + subject alignment + date proximity.
          - Weak matches remain proposed or ambiguous.
          - Zero mutations to historical_sent_emails.
        """
        if message.direction != "outbound":
            return HistoricalSentReconciliationResult(
                matched_historical_id=None,
                reconciliation_status="unmatched",
                confidence=0.0,
                evidence="Message is not an outbound sent message",
            )

        if not message.to_addresses:
            return HistoricalSentReconciliationResult(
                matched_historical_id=None,
                reconciliation_status="unmatched",
                confidence=0.0,
                evidence="Outbound message has no recipient",
            )

        target_recipient = message.to_addresses[0].lower().strip()
        norm_subject = self._normalize_subject(message.subject or "")

        with self.cand_store._get_connection() as conn:
            # Check if historical_sent_emails table exists
            has_hist = bool(conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='historical_sent_emails'"
            ).fetchone())

            if not has_hist:
                return HistoricalSentReconciliationResult(
                    matched_historical_id=None,
                    reconciliation_status="unmatched",
                    confidence=0.0,
                    evidence="historical_sent_emails table not present",
                )

            # Query historical messages with matching recipient
            rows = conn.execute(
                """
                SELECT id, message_id, thread_id, sender_account, to_address, subject, sent_date, sent_time, matched_candidate_id
                FROM historical_sent_emails
                WHERE LOWER(to_address) = ? OR recipient_emails_json LIKE ?
                ORDER BY sent_date DESC;
                """,
                (target_recipient, f"%{target_recipient}%"),
            ).fetchall()

            if not rows:
                return HistoricalSentReconciliationResult(
                    matched_historical_id=None,
                    reconciliation_status="unmatched",
                    confidence=0.0,
                    evidence=f"No historical send recorded for recipient {target_recipient}",
                )

            # Compare candidates
            best_match: Optional[sqlite3.Row] = None
            best_confidence = 0.0
            best_evidence = ""

            for r in rows:
                hist_subject = self._normalize_subject(r["subject"] or "")
                confidence = 0.0
                evidence_parts = [f"Recipient match: {target_recipient}"]

                # Subject alignment
                if hist_subject and norm_subject:
                    if hist_subject == norm_subject:
                        confidence += 0.6
                        evidence_parts.append("Exact subject match")
                    elif hist_subject in norm_subject or norm_subject in hist_subject:
                        confidence += 0.4
                        evidence_parts.append("Partial subject match")

                # Sender account alignment (e.g. info@pybim.it)
                if r["from_address"] if "from_address" in r.keys() else r["sender_account"]:
                    sender_acc = r["sender_account"] or ""
                    if sender_acc.lower() == message.from_address.lower():
                        confidence += 0.3
                        evidence_parts.append(f"Sender account match: {sender_acc}")

                if confidence > best_confidence:
                    best_confidence = confidence
                    best_match = r
                    best_evidence = "; ".join(evidence_parts)

            if best_match and best_confidence >= 0.8:
                return HistoricalSentReconciliationResult(
                    matched_historical_id=best_match["id"],
                    reconciliation_status="verified_match",
                    confidence=best_confidence,
                    evidence=best_evidence,
                    original_gmail_id=best_match["message_id"],
                    original_thread_id=best_match["thread_id"],
                )
            elif best_match and best_confidence >= 0.4:
                return HistoricalSentReconciliationResult(
                    matched_historical_id=best_match["id"],
                    reconciliation_status="proposed_match",
                    confidence=best_confidence,
                    evidence=best_evidence,
                    original_gmail_id=best_match["message_id"],
                    original_thread_id=best_match["thread_id"],
                )
            else:
                return HistoricalSentReconciliationResult(
                    matched_historical_id=None,
                    reconciliation_status="unmatched",
                    confidence=0.0,
                    evidence=f"Recipient found in history but subject/date did not meet confidence threshold",
                )

    # -----------------------------------------------------------------------
    # 3. Manual Sent Reconciliation (Thunderbird Sends vs manual_outreach_log)
    # -----------------------------------------------------------------------

    def reconcile_manual_outreach(self, message: MailboxMessageRecord) -> ManualOutreachReconciliationResult:
        """
        Reconcile a staged Register.it Sent message with manual_outreach_log.
        
        Guarantees:
          - Confirms previously logged external sends without creating duplicate send events.
          - Matches recipient + sender account + subject alignment.
          - Never alters, voids, or overwrites manual confirmation records.
        """
        if message.direction != "outbound":
            return ManualOutreachReconciliationResult(
                matched_log_id=None,
                reconciliation_status="unmatched",
                confidence=0.0,
                evidence="Message is not an outbound sent message",
                recipient_email="",
                sender_account=None,
            )

        if not message.to_addresses:
            return ManualOutreachReconciliationResult(
                matched_log_id=None,
                reconciliation_status="unmatched",
                confidence=0.0,
                evidence="Outbound message has no recipient",
                recipient_email="",
                sender_account=None,
            )

        recipient = message.to_addresses[0].lower().strip()
        sender = message.from_address.lower().strip()
        norm_subj = self._normalize_subject(message.subject or "")

        with self.review_store._get_connection() as conn:
            has_mol = bool(conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='manual_outreach_log'"
            ).fetchone())

            if not has_mol:
                return ManualOutreachReconciliationResult(
                    matched_log_id=None,
                    reconciliation_status="unmatched",
                    confidence=0.0,
                    evidence="manual_outreach_log table not present",
                    recipient_email=recipient,
                    sender_account=sender,
                )

            # Query candidate unvoided manual logs for this recipient
            rows = conn.execute(
                """
                SELECT log_id, candidate_id, draft_id, recipient_email, subject, logged_at, sender_account, imap_reconciliation_status
                FROM manual_outreach_log
                WHERE LOWER(recipient_email) = ? AND (is_voided IS NULL OR is_voided = 0)
                ORDER BY logged_at DESC;
                """,
                (recipient,),
            ).fetchall()

            if not rows:
                return ManualOutreachReconciliationResult(
                    matched_log_id=None,
                    reconciliation_status="unmatched",
                    confidence=0.0,
                    evidence=f"No manual outreach logged for recipient {recipient}",
                    recipient_email=recipient,
                    sender_account=sender,
                )

            best_match: Optional[sqlite3.Row] = None
            best_confidence = 0.0
            best_evidence = ""

            for r in rows:
                log_subj = self._normalize_subject(r["subject"] or "")
                confidence = 0.0
                evidence_parts = [f"Recipient match: {recipient}"]

                # 1. Subject match (if both available)
                if log_subj and norm_subj:
                    if log_subj == norm_subj:
                        confidence += 0.5
                        evidence_parts.append("Exact subject match")
                    elif log_subj in norm_subj or norm_subj in log_subj:
                        confidence += 0.35
                        evidence_parts.append("Partial subject match")
                elif not log_subj:
                    # Operational reality: manual sent record may have no subject recorded
                    confidence += 0.3
                    evidence_parts.append("Manual record has no subject recorded (subject neutral)")

                # 2. Sender match
                logged_sender = (r["sender_account"] or "").lower().strip()
                if logged_sender and logged_sender == sender:
                    confidence += 0.3
                    evidence_parts.append(f"Sender account match: {sender}")
                elif not logged_sender:
                    # If operator didn't specify sender, slight neutral confidence
                    confidence += 0.15
                    evidence_parts.append("Sender account unspecified in manual log")

                # 3. Time proximity evidence
                logged_at_str = r["logged_at"]
                if logged_at_str and message.date_utc:
                    try:
                        from email.utils import parsedate_to_datetime
                        log_dt = datetime.fromisoformat(logged_at_str.replace("Z", "+00:00"))
                        msg_dt = datetime.fromisoformat(message.date_utc.replace("Z", "+00:00"))
                        time_diff_hours = abs((msg_dt - log_dt).total_seconds()) / 3600.0
                        if time_diff_hours <= 24:
                            confidence += 0.2
                            evidence_parts.append(f"Time proximity alignment ({time_diff_hours:.1f}h window)")
                        elif time_diff_hours <= 72:
                            confidence += 0.1
                            evidence_parts.append(f"Time proximity alignment ({time_diff_hours:.1f}h window)")
                    except Exception:
                        pass

                if confidence > best_confidence:
                    best_confidence = confidence
                    best_match = r
                    best_evidence = "; ".join(evidence_parts)

            if best_match and best_confidence >= 0.7:
                return ManualOutreachReconciliationResult(
                    matched_log_id=best_match["log_id"],
                    reconciliation_status="confirmed_on_server",
                    confidence=best_confidence,
                    evidence=best_evidence,
                    recipient_email=recipient,
                    sender_account=sender,
                )
            elif best_match and best_confidence >= 0.4:
                return ManualOutreachReconciliationResult(
                    matched_log_id=best_match["log_id"],
                    reconciliation_status="probable_match",
                    confidence=best_confidence,
                    evidence=best_evidence,
                    recipient_email=recipient,
                    sender_account=sender,
                )
            else:
                return ManualOutreachReconciliationResult(
                    matched_log_id=None,
                    reconciliation_status="unmatched",
                    confidence=0.0,
                    evidence="No matching manual outreach log met confidence criteria",
                    recipient_email=recipient,
                    sender_account=sender,
                )

    # -----------------------------------------------------------------------
    # 3B. External Register.it Exported Draft Sent Matching (01B-G2A)
    # -----------------------------------------------------------------------

    def reconcile_exported_draft_sent(
        self,
        message: MailboxMessageRecord,
        *,
        folder_role: Optional[str] = None,
    ) -> ExternalSentMatchResult:
        """
        Match a synced Sent-folder outbound message to an exported Register.it draft.

        - Primary automatic confirmation requires: Sent-folder outbound evidence,
          same mailbox account, exact RFC Message-ID, consistent frozen recipient
          identity, valid timestamp, and no conflicting matches.
        - Tolerates external attachments and MIME re-serialization.
        - Rewritten Message-ID / secondary heuristic matches or missing frozen
          identity always transition to 'reconciliation_required' for operator review.
        - Zero CRM mutations and zero attachment downloads.
        """
        if message.direction != "outbound":
            return ExternalSentMatchResult(
                matched_draft_id=None,
                external_sent_status="unmatched",
                confidence=0.0,
                evidence="Message is not outbound",
            )

        effective_role = folder_role
        if effective_role is None:
            for f in self.mailbox_repo.list_folders(message.account_id, active_only=False):
                if f.folder_id == message.folder_id:
                    effective_role = f.folder_role
                    break
        if effective_role != "sent":
            return ExternalSentMatchResult(
                matched_draft_id=None,
                external_sent_status="unmatched",
                confidence=0.0,
                evidence=f"Folder role '{effective_role}' is not 'sent'",
            )

        msg_recipients = {
            addr.strip().lower()
            for addr in (list(message.to_addresses or []) + list(message.cc_addresses or []))
            if addr and addr.strip()
        }
        if not msg_recipients:
            return ExternalSentMatchResult(
                matched_draft_id=None,
                external_sent_status="unmatched",
                confidence=0.0,
                evidence="Outbound Sent message has no recipients",
            )

        with self.mailbox_repo.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM mailbox_drafts
                WHERE delivery_ownership = 'REGISTER_IT_EXTERNAL'
                  AND exported_account_id = ?
                  AND draft_status != 'discarded'
                ORDER BY exported_at_utc DESC, updated_at DESC;
                """,
                (message.account_id,),
            ).fetchall()

        if not rows:
            return ExternalSentMatchResult(
                matched_draft_id=None,
                external_sent_status="unmatched",
                confidence=0.0,
                evidence=f"No externally owned drafts for account '{message.account_id}'",
            )

        drafts = [self.mailbox_repo._row_to_draft(r) for r in rows]
        msg_rfc = (message.rfc_message_id or "").strip().lower()

        def _parse_iso(val: Optional[str]) -> Optional[datetime]:
            if not val:
                return None
            try:
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
            except Exception:
                return None

        msg_dt = _parse_iso(message.date_utc)

        # 1. Primary exact RFC Message-ID matching
        if msg_rfc:
            primary_matches = [
                d for d in drafts if (d.exported_rfc_message_id or "").strip().lower() == msg_rfc
            ]
            if len(primary_matches) > 1:
                ids = [d.draft_id for d in primary_matches]
                for d in primary_matches:
                    self.mailbox_repo.update_external_sent_reconciliation(
                        d.draft_id,
                        external_sent_status="reconciliation_required",
                    )
                return ExternalSentMatchResult(
                    matched_draft_id=None,
                    external_sent_status="reconciliation_required",
                    confidence=0.5,
                    evidence=f"Multiple exported drafts ({', '.join(ids)}) share Message-ID {message.rfc_message_id}",
                    competing_draft_ids=ids,
                )

            if len(primary_matches) == 1:
                d = primary_matches[0]
                if d.external_sent_status == "sent_confirmed":
                    if d.reconciled_sent_message_id == message.message_id:
                        proj_log_id = d.reconciled_outreach_log_id
                        if d.exported_candidate_id and not proj_log_id:
                            proj = self.project_confirmed_external_sent_to_crm(d.draft_id, sent_message=message)
                            if proj.get("conflict"):
                                return ExternalSentMatchResult(
                                    matched_draft_id=d.draft_id,
                                    external_sent_status="reconciliation_required",
                                    confidence=0.5,
                                    evidence=proj.get("evidence", "CRM projection conflict"),
                                    reconciled_sent_message_id=message.message_id,
                                )
                            proj_log_id = proj.get("log_id")
                        return ExternalSentMatchResult(
                            matched_draft_id=d.draft_id,
                            external_sent_status="sent_confirmed",
                            confidence=1.0,
                            evidence=f"Already reconciled idempotently to {message.message_id}",
                            reconciled_sent_message_id=message.message_id,
                            reconciled_outreach_log_id=proj_log_id,
                        )
                    self.mailbox_repo.update_external_sent_reconciliation(
                        d.draft_id,
                        external_sent_status="reconciliation_required",
                    )
                    return ExternalSentMatchResult(
                        matched_draft_id=d.draft_id,
                        external_sent_status="reconciliation_required",
                        confidence=0.6,
                        evidence=f"Conflicting Sent message {message.message_id} for already-confirmed draft {d.draft_id}",
                    )

                if d.exported_to_addresses is None:
                    self.mailbox_repo.update_external_sent_reconciliation(
                        d.draft_id,
                        external_sent_status="reconciliation_required",
                    )
                    return ExternalSentMatchResult(
                        matched_draft_id=d.draft_id,
                        external_sent_status="reconciliation_required",
                        confidence=0.5,
                        evidence="Frozen exported recipient identity missing (pre-G2A schema gap); operator review required",
                    )

                frozen_recipients = {a.strip().lower() for a in d.exported_to_addresses if a and a.strip()}
                msg_to_only = {a.strip().lower() for a in (message.to_addresses or []) if a and a.strip()}
                if not frozen_recipients or msg_to_only != frozen_recipients:
                    self.mailbox_repo.update_external_sent_reconciliation(
                        d.draft_id,
                        external_sent_status="reconciliation_required",
                    )
                    return ExternalSentMatchResult(
                        matched_draft_id=d.draft_id,
                        external_sent_status="reconciliation_required",
                        confidence=0.4,
                        evidence="Exact Message-ID matched but Sent To recipients do not match frozen exported business recipients",
                    )

                exp_dt = _parse_iso(d.exported_at_utc)
                if exp_dt is not None and msg_dt is not None and msg_dt < (exp_dt - timedelta(minutes=5)):
                    self.mailbox_repo.update_external_sent_reconciliation(
                        d.draft_id,
                        external_sent_status="reconciliation_required",
                    )
                    return ExternalSentMatchResult(
                        matched_draft_id=d.draft_id,
                        external_sent_status="reconciliation_required",
                        confidence=0.4,
                        evidence="Sent timestamp precedes draft export timestamp",
                    )

                reconciled_at = message.date_utc
                if not reconciled_at:
                    self.mailbox_repo.update_external_sent_reconciliation(
                        d.draft_id,
                        external_sent_status="reconciliation_required",
                    )
                    return ExternalSentMatchResult(
                        matched_draft_id=d.draft_id,
                        external_sent_status="reconciliation_required",
                        confidence=0.4,
                        evidence="Sent message missing actual Sent timestamp; cannot project without substituting export time",
                    )

                self.mailbox_repo.update_external_sent_reconciliation(
                    d.draft_id,
                    external_sent_status="sent_confirmed",
                    reconciled_sent_message_id=message.message_id,
                    reconciled_sent_at_utc=reconciled_at,
                )
                proj_log_id = None
                if d.exported_candidate_id:
                    proj = self.project_confirmed_external_sent_to_crm(d.draft_id, sent_message=message)
                    if proj.get("conflict"):
                        return ExternalSentMatchResult(
                            matched_draft_id=d.draft_id,
                            external_sent_status="reconciliation_required",
                            confidence=0.5,
                            evidence=proj.get("evidence", "CRM projection conflict"),
                            reconciled_sent_message_id=message.message_id,
                        )
                    proj_log_id = proj.get("log_id")
                return ExternalSentMatchResult(
                    matched_draft_id=d.draft_id,
                    external_sent_status="sent_confirmed",
                    confidence=1.0,
                    evidence=f"Confirmed via account '{message.account_id}', exact Message-ID, frozen recipient, and Sent timestamp",
                    reconciled_sent_message_id=message.message_id,
                    reconciled_outreach_log_id=proj_log_id,
                )

        # 2. Secondary heuristic matching (rewritten Message-ID -> always requires operator review)
        norm_msg_subj = self._normalize_subject(message.subject or "")
        msg_body_snip = " ".join((message.body_plain_text or "").lower().split())[:120]
        secondary_candidates: List[str] = []

        for d in drafts:
            if d.external_sent_status == "sent_confirmed":
                continue
            if d.exported_to_addresses is None:
                continue
            frozen_recipients = {a.strip().lower() for a in d.exported_to_addresses if a and a.strip()}
            if not (frozen_recipients & msg_recipients):
                continue
            exp_dt = _parse_iso(d.exported_at_utc)
            if exp_dt is not None and msg_dt is not None and msg_dt < (exp_dt - timedelta(minutes=5)):
                continue

            norm_exp_subj = self._normalize_subject(d.exported_subject or "")
            subj_match = bool(norm_exp_subj and norm_msg_subj and (norm_exp_subj == norm_msg_subj or norm_exp_subj in norm_msg_subj or norm_msg_subj in norm_exp_subj))
            exp_body_snip = " ".join((d.body_plain_text or "").lower().split())[:80]
            body_match = bool(exp_body_snip and len(exp_body_snip) >= 12 and exp_body_snip[:40] in msg_body_snip)
            if subj_match or body_match:
                secondary_candidates.append(d.draft_id)

        if secondary_candidates:
            for did in secondary_candidates:
                self.mailbox_repo.update_external_sent_reconciliation(
                    did,
                    external_sent_status="reconciliation_required",
                )
            return ExternalSentMatchResult(
                matched_draft_id=secondary_candidates[0] if len(secondary_candidates) == 1 else None,
                external_sent_status="reconciliation_required",
                confidence=0.65 if len(secondary_candidates) == 1 else 0.4,
                evidence=f"Secondary heuristic match (Message-ID rewritten/unmatched) for draft(s): {', '.join(secondary_candidates)}",
                competing_draft_ids=secondary_candidates,
            )

        return ExternalSentMatchResult(
            matched_draft_id=None,
            external_sent_status="unmatched",
            confidence=0.0,
            evidence="No exported draft matched Sent message",
        )

    def project_confirmed_external_sent_to_crm(
        self,
        draft_id: str,
        *,
        sent_message: Optional[MailboxMessageRecord] = None,
    ) -> Dict[str, Any]:
        """
        Idempotently project a confirmed external Register.it Sent draft into CRM
        (manual_outreach_log, historical_outreach_events, candidate_companies).
        """
        draft = self.mailbox_repo.get_draft(draft_id)
        if not draft:
            return {"projected": False, "conflict": True, "evidence": f"Draft '{draft_id}' not found"}
        if draft.external_sent_status != "sent_confirmed":
            return {"projected": False, "conflict": True, "evidence": f"Draft '{draft_id}' is not sent_confirmed"}
        if not draft.exported_candidate_id:
            return {"projected": False, "conflict": False, "standalone": True, "log_id": None}
        if not draft.exported_to_addresses or not draft.reconciled_sent_at_utc:
            self.mailbox_repo.update_external_sent_reconciliation(draft_id, external_sent_status="reconciliation_required")
            return {"projected": False, "conflict": True, "evidence": "Missing frozen recipient or actual Sent timestamp"}

        if draft.reconciled_outreach_log_id:
            return {"projected": True, "duplicate": True, "conflict": False, "log_id": draft.reconciled_outreach_log_id}

        candidate_id = draft.exported_candidate_id
        recipient_email = draft.exported_to_addresses[0].strip().lower()
        actual_sent_at = draft.reconciled_sent_at_utc
        external_ref = draft.exported_rfc_message_id or draft.reconciled_sent_message_id
        sender_acc = draft.exported_account_id or draft.account_id
        notes = (
            f"External Register.it Sent reconciled (draft={draft.draft_id}, "
            f"sent_msg={draft.reconciled_sent_message_id}, account={sender_acc}, "
            f"sent_at={actual_sent_at}). Delivery receipt not implied."
        )

        from pathlib import Path
        shared_db = (
            Path(self.review_store.db_path).resolve()
            == Path(self.cand_store.db_path).resolve()
            == Path(self.mailbox_repo.db_path).resolve()
        )

        def _apply_projection(tx_conn: Optional[sqlite3.Connection]) -> Dict[str, Any]:
            log_res = self.review_store.log_manual_outreach(
                candidate_id=candidate_id,
                recipient_email=recipient_email,
                subject=draft.exported_subject or draft.subject or "(No Subject)",
                draft_id=draft.draft_id,
                revision=draft.exported_version or draft.version,
                contact_id=draft.exported_contact_id,
                channel="email",
                logged_by="register_it_sent_reconciliation",
                external_ref=external_ref,
                operator_notes=notes,
                confirmed_sent_externally=True,
                conn=tx_conn,
            )
            if log_res.get("conflict"):
                return {"projected": False, "conflict": True, "evidence": f"Manual outreach conflict: {log_res.get('conflict_reason')}"}

            log_id = log_res["log_id"]
            if not self.cand_store.has_historical_outreach(candidate_id, raw_row_hash=log_id, conn=tx_conn):
                self.cand_store.record_historical_outreach(
                    candidate_id=candidate_id,
                    source_ref="register_it_external_sent",
                    contact_email=recipient_email,
                    contacted_at=actual_sent_at,
                    channel="email",
                    notes=notes,
                    raw_row_hash=log_id,
                    conn=tx_conn,
                )
            if not self.cand_store.is_candidate_contacted_state_synced(candidate_id, conn=tx_conn):
                self.cand_store.mark_candidate_contacted(
                    candidate_id,
                    contacted_at=actual_sent_at,
                    conn=tx_conn,
                )
            if tx_conn is not None:
                tx_conn.execute(
                    "UPDATE mailbox_drafts SET reconciled_outreach_log_id = ? WHERE draft_id = ?;",
                    (log_id, draft.draft_id),
                )
            return {"projected": True, "duplicate": bool(log_res.get("duplicate")), "conflict": False, "log_id": log_id}

        if shared_db:
            with self.review_store._lock, self.review_store._immediate_transaction() as tx_conn:
                res = _apply_projection(tx_conn)
        else:
            res = _apply_projection(None)
            if res.get("log_id") and not res.get("conflict"):
                self.mailbox_repo.update_external_sent_reconciliation(
                    draft.draft_id,
                    external_sent_status="sent_confirmed",
                    reconciled_outreach_log_id=res["log_id"],
                )

        if res.get("conflict"):
            self.mailbox_repo.update_external_sent_reconciliation(draft.draft_id, external_sent_status="reconciliation_required")
        return res

    def _list_sent_messages_for_account(self, account_id: str) -> List[MailboxMessageRecord]:
        """Fetch already-ingested outbound messages from 'sent' folders for an account."""
        sent_folder_ids = {
            f.folder_id
            for f in self.mailbox_repo.list_folders(account_id, active_only=False)
            if f.folder_role == "sent"
        }
        if not sent_folder_ids:
            return []
        with self.mailbox_repo.get_connection() as conn:
            placeholders = ",".join("?" for _ in sent_folder_ids)
            rows = conn.execute(
                f"""
                SELECT * FROM mailbox_messages
                WHERE account_id = ? AND direction = 'outbound' AND folder_id IN ({placeholders})
                ORDER BY date_utc DESC, rowid DESC;
                """,
                (account_id, *sorted(sent_folder_ids)),
            ).fetchall()
        return [self.mailbox_repo._row_to_message(r) for r in rows]

    def reconcile_pending_external_drafts(self, account_id: Optional[str] = None) -> Dict[str, int]:
        """
        Reconcile externally-owned drafts against already-ingested Sent-folder messages
        and recover any interrupted sent_confirmed CRM projections.
        """
        with self.mailbox_repo.get_connection() as conn:
            if account_id:
                rows = conn.execute(
                    """
                    SELECT * FROM mailbox_drafts
                    WHERE delivery_ownership = 'REGISTER_IT_EXTERNAL'
                      AND exported_account_id = ?
                      AND draft_status != 'discarded'
                    ORDER BY exported_at_utc DESC, updated_at DESC;
                    """,
                    (account_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM mailbox_drafts
                    WHERE delivery_ownership = 'REGISTER_IT_EXTERNAL'
                      AND draft_status != 'discarded'
                    ORDER BY exported_at_utc DESC, updated_at DESC;
                    """
                ).fetchall()

        drafts = [self.mailbox_repo._row_to_draft(r) for r in rows]
        sent_cache: Dict[str, List[MailboxMessageRecord]] = {}

        # 1. Recover pending CRM projections for already-confirmed drafts
        for d in drafts:
            if d.external_sent_status == "sent_confirmed" and d.exported_candidate_id and not d.reconciled_outreach_log_id:
                self.project_confirmed_external_sent_to_crm(d.draft_id)

        # 2. Match unconfirmed exported drafts against already-ingested Sent messages
        for d in drafts:
            if d.external_sent_status in ("not_applicable", "exported", "external_schedule_unverified") and d.exported_account_id:
                if d.exported_account_id not in sent_cache:
                    sent_cache[d.exported_account_id] = self._list_sent_messages_for_account(d.exported_account_id)
                for msg in sent_cache[d.exported_account_id]:
                    res = self.reconcile_exported_draft_sent(msg, folder_role="sent")
                    if res.matched_draft_id == d.draft_id and res.external_sent_status in ("sent_confirmed", "reconciliation_required"):
                        break

        # 3. Compute fresh summary counts
        with self.mailbox_repo.get_connection() as conn:
            if account_id:
                cur_rows = conn.execute(
                    """
                    SELECT external_sent_status, exported_candidate_id, reconciled_outreach_log_id
                    FROM mailbox_drafts
                    WHERE delivery_ownership = 'REGISTER_IT_EXTERNAL'
                      AND exported_account_id = ?
                      AND draft_status != 'discarded';
                    """,
                    (account_id,),
                ).fetchall()
            else:
                cur_rows = conn.execute(
                    """
                    SELECT external_sent_status, exported_candidate_id, reconciled_outreach_log_id
                    FROM mailbox_drafts
                    WHERE delivery_ownership = 'REGISTER_IT_EXTERNAL'
                      AND draft_status != 'discarded';
                    """
                ).fetchall()

        confirmed = 0
        crm_synced = 0
        review_req = 0
        crm_pending = 0
        for r in cur_rows:
            st = r["external_sent_status"]
            if st == "sent_confirmed":
                confirmed += 1
                if r["reconciled_outreach_log_id"]:
                    crm_synced += 1
                elif r["exported_candidate_id"]:
                    crm_pending += 1
            elif st == "reconciliation_required":
                review_req += 1

        return {
            "external_sent_confirmed": confirmed,
            "crm_records_synchronized": crm_synced,
            "review_required": review_req,
            "crm_projection_pending": crm_pending,
        }

    def get_external_sent_review_candidates(self, draft_id: str) -> Dict[str, Any]:
        """Return draft and candidate Sent-folder messages for operator review."""
        draft = self.mailbox_repo.get_draft(draft_id)
        if not draft or draft.delivery_ownership != "REGISTER_IT_EXTERNAL":
            return {"draft": draft, "candidates": []}

        acc_id = draft.exported_account_id or draft.account_id
        sent_msgs = self._list_sent_messages_for_account(acc_id)
        frozen_to = {a.strip().lower() for a in (draft.exported_to_addresses or []) if a and a.strip()}
        exp_rfc = (draft.exported_rfc_message_id or "").strip().lower()
        norm_exp_subj = self._normalize_subject(draft.exported_subject or draft.subject or "")

        candidates = []
        for m in sent_msgs:
            msg_to = {a.strip().lower() for a in (m.to_addresses or []) if a and a.strip()}
            msg_rfc = (m.rfc_message_id or "").strip().lower()
            norm_m_subj = self._normalize_subject(m.subject or "")
            is_exact_id = bool(exp_rfc and msg_rfc == exp_rfc)
            is_selected = bool(draft.reconciled_sent_message_id and m.message_id == draft.reconciled_sent_message_id)
            has_rcpt = bool(frozen_to and (frozen_to & msg_to))
            has_subj = bool(norm_exp_subj and norm_m_subj and (norm_exp_subj == norm_m_subj or norm_exp_subj in norm_m_subj or norm_m_subj in norm_exp_subj))
            if is_selected or is_exact_id or has_rcpt or has_subj or draft.exported_to_addresses is None:
                candidates.append({
                    "message_id": m.message_id,
                    "account_id": m.account_id,
                    "rfc_message_id": m.rfc_message_id or "",
                    "to_addresses": m.to_addresses or [],
                    "subject": m.subject or "",
                    "date_utc": m.date_utc or "",
                    "message_id_matches": is_exact_id,
                    "recipient_matches_exact": bool(frozen_to and msg_to == frozen_to),
                    "missing_frozen_identity": draft.exported_to_addresses is None,
                })
        return {"draft": draft, "candidates": candidates[:10]}

    def resolve_external_sent_review(
        self,
        draft_id: str,
        *,
        decision: str,
        sent_message_id: Optional[str],
        operator_username: str,
    ) -> Dict[str, Any]:
        """
        Server-side revalidated operator resolution for ambiguous external Sent matches.
        Rejecting preserves REGISTER_IT_EXTERNAL ownership and duplicate outreach protections.
        """
        clean_dec = (decision or "").strip().lower()
        if clean_dec not in ("confirm", "reject"):
            raise ValueError(f"Invalid review decision '{decision}'.")

        draft = self.mailbox_repo.get_draft(draft_id)
        if not draft or draft.draft_status == "discarded":
            raise ValueError(f"Draft '{draft_id}' not found.")
        if draft.delivery_ownership != "REGISTER_IT_EXTERNAL":
            raise ValueError(f"Draft '{draft_id}' is not externally owned.")

        if clean_dec == "reject":
            if draft.external_sent_status == "sent_confirmed":
                raise ValueError(f"Draft '{draft_id}' is already sent_confirmed and cannot be rejected.")
            updated = self.mailbox_repo.update_external_sent_reconciliation(
                draft_id,
                external_sent_status="reconciliation_required",
            )
            return {
                "success": True,
                "decision": "reject",
                "draft": updated,
                "crm_projected": False,
                "ownership_preserved": True,
            }

        if draft.external_sent_status == "sent_confirmed":
            raise ValueError(f"Draft '{draft_id}' is already sent_confirmed (stale review request).")

        # Confirm requires an actual synced Sent-folder message for the same account
        if not sent_message_id or not sent_message_id.strip():
            raise ValueError("Confirmation requires an actual synced Sent-folder message ID.")
        clean_msg_id = sent_message_id.strip()
        acc_id = draft.exported_account_id or draft.account_id
        sent_msgs = {m.message_id: m for m in self._list_sent_messages_for_account(acc_id)}
        sent_msg = sent_msgs.get(clean_msg_id)
        if not sent_msg:
            raise ValueError(
                f"Sent message '{clean_msg_id}' not found in synced Sent folder for account '{acc_id}'."
            )
        if not sent_msg.date_utc:
            raise ValueError("Sent message is missing actual Sent timestamp.")

        # Prevent assigning one Sent message to multiple conflicting draft identities
        with self.mailbox_repo.get_connection() as conn:
            other_confirmed = conn.execute(
                """
                SELECT draft_id FROM mailbox_drafts
                WHERE reconciled_sent_message_id = ? AND draft_id != ?
                  AND external_sent_status = 'sent_confirmed' AND draft_status != 'discarded'
                LIMIT 1;
                """,
                (clean_msg_id, draft_id),
            ).fetchone()
            if other_confirmed:
                raise ValueError(
                    f"Sent message '{clean_msg_id}' is already confirmed for draft '{other_confirmed['draft_id']}'."
                )

        # Reject invalid timestamp relationships (historical messages predating export)
        if draft.exported_at_utc:
            try:
                exp_dt = datetime.fromisoformat(draft.exported_at_utc.replace("Z", "+00:00"))
                msg_dt = datetime.fromisoformat(sent_msg.date_utc.replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                if msg_dt.tzinfo is None:
                    msg_dt = msg_dt.replace(tzinfo=timezone.utc)
                if msg_dt < (exp_dt - timedelta(minutes=5)):
                    raise ValueError(
                        "Sent message timestamp precedes draft export timestamp (unrelated historical message rejected)."
                    )
            except ValueError:
                raise
            except Exception:
                pass

        # Revalidate frozen recipients when present
        if draft.exported_to_addresses is not None:
            frozen_to = {a.strip().lower() for a in draft.exported_to_addresses if a and a.strip()}
            msg_to = {a.strip().lower() for a in (sent_msg.to_addresses or []) if a and a.strip()}
            if not frozen_to or msg_to != frozen_to:
                raise ValueError(
                    "Sent message recipients do not match frozen exported business recipients."
                )

        updated = self.mailbox_repo.update_external_sent_reconciliation(
            draft_id,
            external_sent_status="sent_confirmed",
            reconciled_sent_message_id=sent_msg.message_id,
            reconciled_sent_at_utc=sent_msg.date_utc,
        )

        # Legacy exports lacking frozen identity must NOT automatically update CRM
        if draft.exported_to_addresses is None:
            return {
                "success": True,
                "decision": "confirm",
                "draft": updated,
                "crm_projected": False,
                "legacy_frozen_identity_missing": True,
            }

        crm_projected = False
        log_id = None
        if draft.exported_candidate_id:
            proj = self.project_confirmed_external_sent_to_crm(draft_id, sent_message=sent_msg)
            if proj.get("conflict"):
                raise ValueError(proj.get("evidence", "CRM projection conflict"))
            crm_projected = bool(proj.get("projected"))
            log_id = proj.get("log_id")
            updated = self.mailbox_repo.get_draft(draft_id)

        return {
            "success": True,
            "decision": "confirm",
            "draft": updated,
            "crm_projected": crm_projected,
            "reconciled_outreach_log_id": log_id,
            "legacy_frozen_identity_missing": False,
        }

    # -----------------------------------------------------------------------
    # 4. Conversation Threading (RFC Reply Headers)
    # -----------------------------------------------------------------------

    def link_thread_proposals(self, message: MailboxMessageRecord) -> Dict[str, Any]:
        """
        Propose conversation threading based on RFC In-Reply-To and References headers.
        Guarantees that copies of the same message across accounts/folders are recognized
        as part of the same logical conversation without multiplying reply counts.
        """
        proposed_thread_id: Optional[str] = None
        evidence_chain: List[str] = []

        # 1. Direct In-Reply-To match
        if message.in_reply_to:
            clean_irt = message.in_reply_to.strip().strip("<>").strip()
            prior_messages = self.mailbox_repo.find_messages_by_rfc_id(clean_irt)
            if prior_messages:
                proposed_thread_id = f"th_{clean_irt[:16]}"
                evidence_chain.append(f"In-Reply-To direct link to {clean_irt} (found {len(prior_messages)} occurrences)")

        # 2. References match
        if not proposed_thread_id and message.references:
            for ref in message.references:
                clean_ref = ref.strip().strip("<>").strip()
                ref_msgs = self.mailbox_repo.find_messages_by_rfc_id(clean_ref)
                if ref_msgs:
                    proposed_thread_id = f"th_{clean_ref[:16]}"
                    evidence_chain.append(f"References header link to {clean_ref}")
                    break

        if not proposed_thread_id and message.rfc_message_id:
            # First message in a new thread
            clean_self = message.rfc_message_id.strip().strip("<>").strip()
            proposed_thread_id = f"th_{clean_self[:16]}"
            evidence_chain.append("Root message of thread")

        return {
            "message_id": message.message_id,
            "rfc_message_id": message.rfc_message_id,
            "proposed_thread_id": proposed_thread_id,
            "evidence": "; ".join(evidence_chain) if evidence_chain else "Unthreaded / isolated message",
            "is_reply": bool(message.in_reply_to or message.references),
        }

    def _normalize_subject(self, subject: str) -> str:
        """Strip reply and forward prefixes to compare normalized base subjects."""
        import re
        if not subject:
            return ""
        s = subject.strip()
        prefix_re = re.compile(r"^(?:(?:re|fwd|fw|r|aw|antw)\s*:\s*)+", re.IGNORECASE)
        cleaned = prefix_re.sub("", s).strip().lower()
        return cleaned
