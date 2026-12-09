"""
sales_engine/inbox/draft_export_service.py
EARLY-RELEASE-01B-B: Register.it Direct Draft Export Service.

Exports an approved local Sales-AI draft into the authoritative Register.it IMAP
Drafts folder using IMAP APPEND (\\Draft) so the owner can review/schedule it
directly in Register.it Webmail without Thunderbird.

Invariants:
- Keeps RegisterItReadOnlyIMAPProvider strictly read-only; uses an explicitly
  scoped writable IMAP4_SSL connection solely for Drafts inspection/APPEND.
- Never submits SMTP, never creates outbound_jobs, never schedules internally,
  and never marks a company/draft as contacted or sent.
- Reserves ownership ('REGISTER_IT_EXTERNAL') & stable Message-ID before network
  access; transitions ambiguous APPEND outcomes to 'export_uncertain' without
  blind retries.
"""

from __future__ import annotations

import hashlib
import imaplib
import json
import logging
import re
import ssl
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from sales_engine.inbox.credential_store import MailboxCredentialStore
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.models import MailboxAccountRecord, MailboxDraftRecord
from sales_engine.inbox.providers.register_it import RegisterItReadOnlyIMAPProvider
from sales_engine.sending.mime_builder import (
    build_mime_message,
    generate_rfc_message_id,
    validate_message_payload,
)
from sales_engine.sending.outbound_queue_store import OutboundQueueStore
from sales_engine.sending.outbound_safeguards import (
    AUTHORIZED_ACCOUNT_IDS,
    AUTHORIZED_SENDER_EMAILS,
    OutboundSafeguardService,
    SafeguardViolationError,
)

logger = logging.getLogger(__name__)

_APPENDUID_RE = re.compile(r"\[APPENDUID\s+(\d+)\s+(\d+)\]", re.IGNORECASE)
_UIDVALIDITY_RE = re.compile(r"UIDVALIDITY\s+(\d+)", re.IGNORECASE)


class DraftExportError(Exception):
    """Raised when pre-export validation, ownership, or folder discovery fails."""


class DraftExportUncertainError(DraftExportError):
    """Raised when an IMAP APPEND outcome is uncertain and manual verification is required."""


class RegisterItDraftExportService:
    """Exports local Composer drafts into Register.it IMAP Drafts safely."""

    def __init__(
        self,
        db_path: str,
        credential_store: Optional[MailboxCredentialStore] = None,
        imap_client_factory: Optional[Callable[[MailboxAccountRecord, str], Any]] = None,
        timeout: float = 20.0,
    ):
        self.db_path = str(db_path)
        self.repo = MailboxRepository(db_path=self.db_path)
        self.queue_store = OutboundQueueStore(db_path=self.db_path)
        self.safeguards = OutboundSafeguardService(db_path=self.db_path)
        self.credential_store = credential_store or MailboxCredentialStore()
        self.folder_inspector = RegisterItReadOnlyIMAPProvider(credential_store=self.credential_store)
        self._imap_client_factory = imap_client_factory
        self.timeout = timeout

    @staticmethod
    def compute_content_sha256(draft: MailboxDraftRecord) -> str:
        """Compute deterministic content hash of draft fields used in MIME export."""
        payload = {
            "account_id": draft.account_id,
            "sender_email": (draft.sender_email or "").strip().lower(),
            "signature_select": draft.signature_select or "auto",
            "to_addresses": list(draft.to_addresses or []),
            "cc_addresses": list(draft.cc_addresses or []),
            "bcc_addresses": list(draft.bcc_addresses or []),
            "subject": draft.subject or "",
            "body_plain_text": draft.body_plain_text or "",
            "body_html_sanitized": draft.body_html_sanitized or "",
        }
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def _connect_writable_imap(self, account: MailboxAccountRecord) -> Any:
        """Open an explicitly scoped TLS IMAP connection for Drafts APPEND."""
        if not account.imap_host or not account.imap_port:
            raise DraftExportError(f"Account '{account.account_id}' has invalid IMAP host/port.")

        cred_ref = account.credential_ref or account.account_id
        password = self.credential_store.get_credential(cred_ref)
        if not password:
            raise DraftExportError(
                f"No stored credentials available for account '{account.account_id}' (ref: '{cred_ref}')."
            )

        if self._imap_client_factory is not None:
            return self._imap_client_factory(account, password)

        ctx = ssl.create_default_context()
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        client = imaplib.IMAP4_SSL(
            host=account.imap_host,
            port=account.imap_port,
            ssl_context=ctx,
            timeout=self.timeout,
        )
        client.login(account.email_address, password)
        return client

    def discover_drafts_folder(self, account: MailboxAccountRecord, client: Any) -> str:
        """
        Discover the single authoritative Drafts folder via RFC 6154 / multilingual heuristics.
        Fails closed if no Drafts folder exists or if folder identity is ambiguous.
        """
        discovered = self.folder_inspector.discover_folders(account, client=client)
        draft_folders = [f for f in discovered if f.folder_role == "drafts"]
        if not draft_folders:
            raise DraftExportError("No IMAP Drafts folder discovered for this mailbox.")
        if len(draft_folders) == 1:
            return str(draft_folders[0].folder_name)

        rfc_marked = [
            f for f in draft_folders if any(flag.lower() == r"\drafts" for flag in (f.imap_flags or []))
        ]
        if len(rfc_marked) == 1:
            return str(rfc_marked[0].folder_name)

        names = ", ".join(str(f.folder_name) for f in draft_folders)
        raise DraftExportError(f"Ambiguous IMAP Drafts folders discovered: {names}")

    @staticmethod
    def _find_draft_uids_by_message_id(client: Any, drafts_folder: str, rfc_message_id: str) -> List[str]:
        """Search Drafts folder for exact RFC Message-ID matches."""
        status, resp = client.select(drafts_folder, readonly=True)
        if status != "OK":
            status, resp = client.select(drafts_folder)
            if status != "OK":
                raise DraftExportError(f"Cannot select Drafts folder '{drafts_folder}': {resp}")

        search_query = f'HEADER Message-ID "{rfc_message_id.strip()}"'
        status, data = client.uid("SEARCH", None, search_query)
        if status != "OK":
            raise DraftExportError(f"IMAP UID SEARCH failed in '{drafts_folder}': {data}")

        if not data or not data[0]:
            return []
        raw = data[0].decode("ascii", errors="ignore") if isinstance(data[0], (bytes, bytearray)) else str(data[0])
        return [tok.strip() for tok in raw.split() if tok.strip()]

    @staticmethod
    def _get_folder_uidvalidity(client: Any, folder_name: str) -> Optional[int]:
        """Fetch folder UIDVALIDITY via IMAP STATUS (best-effort)."""
        try:
            status, data = client.status(folder_name, "(UIDVALIDITY)")
            if status != "OK" or not data:
                return None
            raw = data[0].decode("ascii", errors="ignore") if isinstance(data[0], (bytes, bytearray)) else str(data[0])
            match = _UIDVALIDITY_RE.search(raw)
            return int(match.group(1)) if match else None
        except Exception:
            return None

    @staticmethod
    def _parse_appenduid(append_resp: Any) -> Tuple[Optional[int], Optional[str]]:
        """Extract (uidvalidity, uid) from RFC 4315 APPENDUID response code if present."""
        if not append_resp:
            return None, None
        parts = append_resp if isinstance(append_resp, (list, tuple)) else [append_resp]
        for item in parts:
            text = item.decode("ascii", errors="ignore") if isinstance(item, (bytes, bytearray)) else str(item)
            match = _APPENDUID_RE.search(text)
            if match:
                return int(match.group(1)), match.group(2)
        return None, None

    def _check_active_internal_job(self, draft_id: str) -> None:
        """Fail closed if an active internal outbound job exists for this draft."""
        try:
            existing_job = self.queue_store.get_job_by_draft_id(draft_id)
        except Exception:
            return
        if existing_job and existing_job.status in ("scheduled", "sending", "smtp_accepted", "acceptance_unknown"):
            raise DraftExportError(
                f"Cannot export draft '{draft_id}': conflicting active internal outbound job '{existing_job.job_id}' ({existing_job.status})."
            )

    @staticmethod
    def _sanitize_error(exc: Exception) -> str:
        """Sanitize error messages so no credentials or raw secrets leak to UI/DB."""
        msg = re.sub(r"(?i)(password|passwd|secret|token|credential)\s*[:=]\s*\S+", r"\1=[REDACTED]", str(exc))
        msg = re.sub(r"\s+", " ", msg).strip()
        return msg[:240]

    def _check_duplicate_outreach(self, draft: MailboxDraftRecord, clean_all: List[str]) -> None:
        """Prevent duplicate outreach when a candidate/draft already has active/confirmed delivery."""
        if not draft.candidate_id:
            return
        with self.repo.get_connection() as conn:
            other = conn.execute(
                """
                SELECT draft_id, draft_status, delivery_ownership, export_status, external_sent_status FROM mailbox_drafts
                WHERE candidate_id = ? AND draft_id != ? AND draft_status != 'discarded'
                  AND (
                    delivery_ownership = 'REGISTER_IT_EXTERNAL'
                    OR export_status IN ('exporting', 'exported', 'export_uncertain')
                    OR external_sent_status IN ('exported', 'external_schedule_unverified', 'sent_confirmed', 'reconciliation_required')
                    OR draft_status IN ('scheduled', 'sending', 'sent')
                  )
                LIMIT 1;
                """,
                (draft.candidate_id, draft.draft_id),
            ).fetchone()
            if other:
                raise DraftExportError(
                    f"Duplicate outreach blocked: candidate '{draft.candidate_id}' already has active/external draft '{other['draft_id']}' ({other['delivery_ownership']}/{other['export_status']}/{other['external_sent_status']})."
                )
            has_mol = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_outreach_log';"
            ).fetchone()
            if has_mol:
                mol_row = conn.execute(
                    "SELECT log_id FROM manual_outreach_log WHERE candidate_id = ? AND (is_voided IS NULL OR is_voided = 0) LIMIT 1;",
                    (draft.candidate_id,),
                ).fetchone()
                if mol_row:
                    raise DraftExportError(
                        f"Duplicate outreach blocked: candidate '{draft.candidate_id}' already has confirmed manual outreach '{mol_row['log_id']}'."
                    )
            has_jobs = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outbound_jobs';"
            ).fetchone()
            if has_jobs:
                row = conn.execute(
                    """
                    SELECT job_id, status FROM outbound_jobs
                    WHERE candidate_id = ? AND status IN ('scheduled', 'sending', 'smtp_accepted')
                    LIMIT 1;
                    """,
                    (draft.candidate_id,),
                ).fetchone()
                if row:
                    raise DraftExportError(
                        f"Duplicate outreach blocked: candidate '{draft.candidate_id}' already has active outbound job '{row['job_id']}' ({row['status']})."
                    )

    def export_draft_to_register_it(
        self,
        draft_id: str,
        operator_username: str = "admin",
        expected_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Export a local draft to Register.it IMAP Drafts using IMAP APPEND (\\Draft).
        """
        draft = self.repo.get_draft(draft_id)
        if not draft:
            raise DraftExportError(f"Draft '{draft_id}' not found.")

        if draft.account_id not in AUTHORIZED_ACCOUNT_IDS or (draft.sender_email or "").strip().lower() not in AUTHORIZED_SENDER_EMAILS:
            raise DraftExportError(f"Unauthorized sender account '{draft.account_id}' / '{draft.sender_email}'.")

        account = self.repo.get_account(draft.account_id)
        if not account or (account.email_address or "").strip().lower() != (draft.sender_email or "").strip().lower():
            raise DraftExportError(f"Mailbox account '{draft.account_id}' is missing or mismatched with sender '{draft.sender_email}'.")

        if draft.draft_status not in ("draft", "ready_to_schedule"):
            raise DraftExportError(
                f"Cannot export draft '{draft_id}' with status '{draft.draft_status}'. Scheduled, sent, or discarded drafts cannot be exported."
            )

        self._check_active_internal_job(draft_id)

        content_sha256 = self.compute_content_sha256(draft)

        # Idempotent short-circuit for already-exported identical version
        if draft.export_status == "exported":
            if draft.exported_version == draft.version and draft.exported_content_sha256 == content_sha256:
                return {
                    "success": True,
                    "action": "ALREADY_EXPORTED",
                    "draft": draft,
                    "rfc_message_id": draft.exported_rfc_message_id,
                    "remote_folder": draft.exported_remote_folder,
                    "imap_uid": draft.exported_imap_uid,
                    "imap_uidvalidity": draft.exported_imap_uidvalidity,
                }
            raise DraftExportError(
                f"Draft '{draft_id}' was modified after export (exported v{draft.exported_version}, current v{draft.version}). Duplicate the draft to export a new message."
            )

        if draft.export_status == "export_uncertain":
            raise DraftExportUncertainError(
                f"Draft '{draft_id}' has an uncertain previous export; verify Register.it Drafts manually before taking action."
            )

        if draft.export_status == "exporting":
            raise DraftExportError(f"Export is already in progress for draft '{draft_id}'.")

        # Validate recipients, PEC, DNC suppression, CRM exclusion, and placeholders before reserving
        try:
            clean_to = self.safeguards.validate_pre_queue(
                account_id=draft.account_id,
                sender_email=draft.sender_email,
                recipients=draft.to_addresses,
                candidate_id=draft.candidate_id,
            )
            clean_cc = self.safeguards.validate_recipients(draft.cc_addresses) if draft.cc_addresses else []
            if clean_cc:
                self.safeguards.check_suppression(clean_cc)
            clean_bcc = self.safeguards.validate_recipients(draft.bcc_addresses) if draft.bcc_addresses else []
            if clean_bcc:
                self.safeguards.check_suppression(clean_bcc)
        except SafeguardViolationError as exc:
            raise DraftExportError(str(exc)) from exc

        excl = self.safeguards.check_crm_exclusion(draft.candidate_id, clean_to + clean_cc + clean_bcc)
        if excl:
            raise DraftExportError(
                f"Candidate '{draft.candidate_id}' is excluded ({excl.get('exclusion_reason')})."
            )

        self._check_duplicate_outreach(draft, clean_to + clean_cc + clean_bcc)

        payload_errors = validate_message_payload(
            subject=draft.subject,
            plain_text=draft.body_plain_text,
            html_text=draft.body_html_sanitized,
        )
        if payload_errors:
            raise DraftExportError("; ".join(payload_errors))

        # Reuse stable Message-ID if previously reserved (e.g. after pre-APPEND credential/connect failure)
        rfc_message_id = draft.exported_rfc_message_id or generate_rfc_message_id(draft.sender_email)

        email_msg, _ = build_mime_message(
            sender_email=draft.sender_email,
            to_addresses=clean_to,
            subject=draft.subject,
            body_plain_text=draft.body_plain_text,
            body_html_sanitized=draft.body_html_sanitized,
            cc_addresses=clean_cc,
            bcc_addresses=clean_bcc,
            rfc_message_id=rfc_message_id,
            account_id=draft.account_id,
            signature_select=draft.signature_select,
        )
        # Preserve BCC on editable IMAP Drafts for mailbox owner visibility (outbound SMTP still strips Bcc)
        if clean_bcc and "Bcc" not in email_msg:
            email_msg["Bcc"] = ", ".join(clean_bcc)
        raw_mime_bytes = email_msg.as_bytes()

        # Atomically reserve ownership and exporting lock BEFORE any network I/O
        reserved = self.repo.reserve_draft_export(
            draft_id=draft.draft_id,
            expected_version=expected_version if expected_version is not None else draft.version,
            account_id=draft.account_id,
            rfc_message_id=rfc_message_id,
            content_sha256=content_sha256,
            operator_username=operator_username,
        )

        # Pre-APPEND connection & folder discovery (failures before APPEND leave no remote draft)
        try:
            client = self._connect_writable_imap(account)
        except Exception as exc:
            safe_err = self._sanitize_error(exc)
            self.repo.finalize_draft_export(
                draft.draft_id,
                export_status="export_failed",
                operator_username=operator_username,
                error_message=safe_err,
                preserve_external_ownership=False,
            )
            raise DraftExportError(safe_err) from exc

        try:
            try:
                drafts_folder = self.discover_drafts_folder(account, client)
                existing_uids = self._find_draft_uids_by_message_id(client, drafts_folder, rfc_message_id)
            except Exception as exc:
                safe_err = self._sanitize_error(exc)
                self.repo.finalize_draft_export(
                    draft.draft_id,
                    export_status="export_failed",
                    operator_username=operator_username,
                    error_message=safe_err,
                    preserve_external_ownership=False,
                )
                raise DraftExportError(safe_err) from exc

            if len(existing_uids) == 1:
                uidvalidity = self._get_folder_uidvalidity(client, drafts_folder)
                now_utc = datetime.now(timezone.utc).isoformat()
                finalized = self.repo.finalize_draft_export(
                    draft.draft_id,
                    export_status="exported",
                    operator_username=operator_username,
                    remote_folder=drafts_folder,
                    imap_uid=existing_uids[0],
                    imap_uidvalidity=uidvalidity,
                    exported_version=reserved.version,
                    exported_at_utc=now_utc,
                    preserve_external_ownership=True,
                )
                return {
                    "success": True,
                    "action": "RECOVERED_EXISTING_DRAFT",
                    "draft": finalized,
                    "rfc_message_id": rfc_message_id,
                    "remote_folder": drafts_folder,
                    "imap_uid": existing_uids[0],
                    "imap_uidvalidity": uidvalidity,
                }

            if len(existing_uids) > 1:
                err = f"Multiple remote drafts ({len(existing_uids)}) already match Message-ID {rfc_message_id} in '{drafts_folder}'."
                self.repo.finalize_draft_export(
                    draft.draft_id,
                    export_status="export_uncertain",
                    operator_username=operator_username,
                    remote_folder=drafts_folder,
                    error_message=err,
                    preserve_external_ownership=True,
                )
                raise DraftExportUncertainError(err)

            # Live/Mocked IMAP APPEND with \Draft flag
            internal_date = imaplib.Time2Internaldate(time.time())
            try:
                append_status, append_resp = client.append(
                    drafts_folder,
                    r"(\Draft)",
                    internal_date,
                    raw_mime_bytes,
                )
                if append_status != "OK":
                    raise RuntimeError(f"IMAP APPEND returned {append_status}: {append_resp}")
            except Exception as append_exc:
                # Uncertain APPEND outcome: search once, never blindly retry APPEND
                try:
                    verify_uids = self._find_draft_uids_by_message_id(client, drafts_folder, rfc_message_id)
                except Exception:
                    verify_uids = []

                if len(verify_uids) == 1:
                    uidvalidity = self._get_folder_uidvalidity(client, drafts_folder)
                    now_utc = datetime.now(timezone.utc).isoformat()
                    finalized = self.repo.finalize_draft_export(
                        draft.draft_id,
                        export_status="exported",
                        operator_username=operator_username,
                        remote_folder=drafts_folder,
                        imap_uid=verify_uids[0],
                        imap_uidvalidity=uidvalidity,
                        exported_version=reserved.version,
                        exported_at_utc=now_utc,
                        preserve_external_ownership=True,
                    )
                    return {
                        "success": True,
                        "action": "APPENDED_WITH_RECOVERY",
                        "draft": finalized,
                        "rfc_message_id": rfc_message_id,
                        "remote_folder": drafts_folder,
                        "imap_uid": verify_uids[0],
                        "imap_uidvalidity": uidvalidity,
                    }

                # 0 matches or >1 matches after uncertain APPEND -> EXPORT_UNCERTAIN (never assume absent)
                safe_err = self._sanitize_error(append_exc)
                err = f"Uncertain IMAP APPEND outcome for '{draft.draft_id}': {safe_err}"
                self.repo.finalize_draft_export(
                    draft.draft_id,
                    export_status="export_uncertain",
                    operator_username=operator_username,
                    remote_folder=drafts_folder,
                    error_message=err,
                    preserve_external_ownership=True,
                )
                raise DraftExportUncertainError(err) from append_exc

            # APPEND succeeded: extract APPENDUID or search UID + STATUS UIDVALIDITY
            uidvalidity, imap_uid = self._parse_appenduid(append_resp)
            if not imap_uid:
                try:
                    found_uids = self._find_draft_uids_by_message_id(client, drafts_folder, rfc_message_id)
                    if len(found_uids) == 1:
                        imap_uid = found_uids[0]
                except Exception:
                    imap_uid = None
            if uidvalidity is None:
                uidvalidity = self._get_folder_uidvalidity(client, drafts_folder)

            now_utc = datetime.now(timezone.utc).isoformat()
            finalized = self.repo.finalize_draft_export(
                draft.draft_id,
                export_status="exported",
                operator_username=operator_username,
                remote_folder=drafts_folder,
                imap_uid=imap_uid,
                imap_uidvalidity=uidvalidity,
                exported_version=reserved.version,
                exported_at_utc=now_utc,
                preserve_external_ownership=True,
            )
            return {
                "success": True,
                "action": "EXPORTED",
                "draft": finalized,
                "rfc_message_id": rfc_message_id,
                "remote_folder": drafts_folder,
                "imap_uid": imap_uid,
                "imap_uidvalidity": uidvalidity,
            }
        finally:
            try:
                client.logout()
            except Exception:
                pass
