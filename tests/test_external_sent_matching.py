import sqlite3
import subprocess
import sys

import pytest

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany, CompanyTier
from sales_engine.inbox.draft_export_service import RegisterItDraftExportService
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.models import (
    MailboxAccountRecord,
    MailboxDraftRecord,
    MailboxFolderRecord,
    MailboxMessageRecord,
)
from sales_engine.inbox.reconciliation_service import MailboxReconciliationService
from sales_engine.sending.outbound_queue_store import OutboundQueueStore
from sales_engine.sending.review_store import ReviewStore


class _FakeIMAPClient:
    def __init__(self, uid="101", uv=99001):
        self._uid = uid
        self._uv = uv

    def list(self):
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Drafts) "/" "Drafts"',
            b'(\\HasNoChildren \\Sent) "/" "Sent"',
        ]

    def select(self, folder, readonly=False):
        return "OK", [b"1"]

    def status(self, folder, item):
        return "OK", [f'"{folder}" (UIDVALIDITY {self._uv})'.encode("ascii")]

    def uid(self, cmd, arg1, query):
        return "OK", [b""]

    def append(self, folder, flags, dt, msg):
        return "OK", [f"[APPENDUID {self._uv} {self._uid}] APPEND completed".encode("ascii")]

    def logout(self):
        return "BYE", [b"ok"]


class _FakeCreds:
    def get_credential(self, ref):
        return f"secret_{ref}"


@pytest.fixture
def sent_match_env(tmp_path):
    db_path = tmp_path / "sent_match_qa.db"
    cstore = CandidateStore(db_path=str(db_path))
    cid = "cand:domain:matchtest.it"
    cstore.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Match Test S.r.l.",
            normalized_company_name="match test srl",
            company_domain="matchtest.it",
            country="Italy",
            city="Bolzano",
            company_tier=CompanyTier.tier_1,
        )
    )
    repo = MailboxRepository(db_path=str(db_path))
    repo.apply_migrations()
    OutboundQueueStore(db_path=str(db_path)).apply_schema()
    ReviewStore(db_path=str(db_path))

    for acc_id, em, disp in (
        ("acc_info_com", "info@pybim.com", "pyBIM Global"),
        ("acc_info_it", "info@pybim.it", "pyBIM Italia"),
    ):
        repo.save_account(
            MailboxAccountRecord(
                account_id=acc_id,
                email_address=em,
                display_name=disp,
                account_role="primary_sales",
                imap_host="imap.securemail.pro",
                imap_port=993,
                smtp_host="authsmtp.securemail.pro",
                smtp_port=465,
                credential_ref=f"cred_{acc_id}",
                is_active=True,
            )
        )
        repo.save_folder(
            MailboxFolderRecord(
                folder_id=f"fld_{acc_id}_sent",
                account_id=acc_id,
                folder_name="Sent",
                folder_role="sent",
            )
        )
    return {"db_path": str(db_path), "repo": repo, "cstore": cstore, "cid": cid}


def _export_draft(env, draft_id, account_id="acc_info_it", recipient="client@matchtest.it", subject="Proposta BIM", candidate_id=None):
    repo: MailboxRepository = env["repo"]
    sender = "info@pybim.it" if account_id == "acc_info_it" else "info@pybim.com"
    repo.save_draft(
        MailboxDraftRecord(
            draft_id=draft_id,
            account_id=account_id,
            sender_email=sender,
            signature_select="auto",
            to_addresses=[recipient],
            subject=subject,
            body_plain_text="Buongiorno, allego proposta tecnica BIM.",
            body_html_sanitized="<p>Buongiorno, allego proposta tecnica BIM.</p>",
            candidate_id=candidate_id,
            draft_status="draft",
            created_by="admin",
            updated_by="admin",
            version=1,
        )
    )
    svc = RegisterItDraftExportService(
        db_path=env["db_path"],
        credential_store=_FakeCreds(),
        imap_client_factory=lambda acc, pwd: _FakeIMAPClient(),
    )
    res = svc.export_draft_to_register_it(draft_id, operator_username="admin")
    return res["draft"]


def _sent_msg(account_id, rfc_message_id, to_addr="client@matchtest.it", subject="Proposta BIM", msg_id="msg_sent_1", date_utc="2026-12-09T14:00:00+00:00", has_att=False, body="Buongiorno, allego proposta tecnica BIM."):
    sender = "info@pybim.it" if account_id == "acc_info_it" else "info@pybim.com"
    return MailboxMessageRecord(
        message_id=msg_id,
        account_id=account_id,
        folder_id=f"fld_{account_id}_sent",
        imap_uid="500",
        imap_uidvalidity=99001,
        rfc_message_id=rfc_message_id,
        from_address=sender,
        to_addresses=[to_addr],
        subject=subject,
        date_utc=date_utc,
        direction="outbound",
        body_plain_text=body,
        has_attachments=has_att,
        attachments_metadata=[{"filename": "offerta.pdf", "size": 12345}] if has_att else [],
    )


@pytest.mark.parametrize("account_id", ["acc_info_it", "acc_info_com"])
def test_01_primary_match_with_external_attachment_and_idempotency(sent_match_env, account_id):
    draft = _export_draft(sent_match_env, f"drf_{account_id}", account_id=account_id, candidate_id=sent_match_env["cid"])
    assert draft.external_sent_status == "exported"
    assert draft.exported_to_addresses == ["client@matchtest.it"]

    # Local edit after export changes mutable to_addresses; matcher must use frozen identity
    edited = sent_match_env["repo"].get_draft(draft.draft_id)
    edited.to_addresses = ["other@wrong.it"]
    sent_match_env["repo"].save_draft(edited)

    # Sent message has external attachment & re-serialized MIME, same Message-ID & frozen recipient
    sent_m = _sent_msg(account_id, draft.exported_rfc_message_id, to_addr="client@matchtest.it", has_att=True)
    rec_svc = MailboxReconciliationService(mailbox_repo=sent_match_env["repo"])
    r1 = rec_svc.reconcile_exported_draft_sent(sent_m, folder_role="sent")
    assert r1.external_sent_status == "sent_confirmed"
    assert r1.matched_draft_id == draft.draft_id
    assert r1.reconciled_outreach_log_id is not None

    # Idempotent repeat call must not create duplicate CRM records
    r2 = rec_svc.reconcile_exported_draft_sent(sent_m, folder_role="sent")
    assert r2.external_sent_status == "sent_confirmed"
    assert r2.matched_draft_id == draft.draft_id
    assert r2.reconciled_outreach_log_id == r1.reconciled_outreach_log_id

    saved = sent_match_env["repo"].get_draft(draft.draft_id)
    assert saved.delivery_ownership == "REGISTER_IT_EXTERNAL"
    assert saved.external_sent_status == "sent_confirmed"
    assert saved.reconciled_sent_message_id == "msg_sent_1"
    assert saved.reconciled_sent_at_utc == "2026-12-09T14:00:00+00:00"
    assert saved.reconciled_outreach_log_id == r1.reconciled_outreach_log_id

    # Exactly 1 manual_outreach_log, 1 historical_outreach_events, and candidate marked contacted with actual Sent timestamp
    with sqlite3.connect(sent_match_env["db_path"]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM manual_outreach_log").fetchone()[0] == 1
        hist = conn.execute("SELECT source_ref, contacted_at FROM historical_outreach_events WHERE candidate_id=?", (sent_match_env["cid"],)).fetchall()
        assert len(hist) == 1
        assert hist[0][0] == "register_it_external_sent"
        assert hist[0][1] == "2026-12-09T14:00:00+00:00"
        cand_row = conn.execute("SELECT historical_contact_status, cold_outreach_allowed FROM candidate_companies WHERE candidate_id=?", (sent_match_env["cid"],)).fetchone()
        assert cand_row[0] == "contacted" and cand_row[1] == 0


def test_02_wrong_account_wrong_recipient_and_non_sent_folder_rejected(sent_match_env):
    draft = _export_draft(sent_match_env, "drf_it_only", account_id="acc_info_it")
    rec_svc = MailboxReconciliationService(mailbox_repo=sent_match_env["repo"])

    # Non-sent folder ignored
    r_drafts = rec_svc.reconcile_exported_draft_sent(
        _sent_msg("acc_info_it", draft.exported_rfc_message_id),
        folder_role="drafts",
    )
    assert r_drafts.external_sent_status == "unmatched"

    # Wrong account ignored
    r_wrong_acc = rec_svc.reconcile_exported_draft_sent(
        _sent_msg("acc_info_com", draft.exported_rfc_message_id),
        folder_role="sent",
    )
    assert r_wrong_acc.external_sent_status == "unmatched"

    # Exact Message-ID but wrong recipient -> fails closed to reconciliation_required
    r_wrong_rcpt = rec_svc.reconcile_exported_draft_sent(
        _sent_msg("acc_info_it", draft.exported_rfc_message_id, to_addr="stranger@elsewhere.it"),
        folder_role="sent",
    )
    assert r_wrong_rcpt.external_sent_status == "reconciliation_required"
    assert sent_match_env["repo"].get_draft("drf_it_only").external_sent_status == "reconciliation_required"


def test_03_rewritten_message_id_and_conflicting_matches_require_review(sent_match_env):
    d1 = _export_draft(sent_match_env, "drf_rw", account_id="acc_info_com", recipient="rw@matchtest.it", subject="Offerta BIM 2026")
    rec_svc = MailboxReconciliationService(mailbox_repo=sent_match_env["repo"])

    # Register.it rewrote Message-ID -> secondary match must NOT auto-confirm
    rw_msg = _sent_msg("acc_info_com", "<rewritten-by-webmail@register.it>", to_addr="rw@matchtest.it", subject="Offerta BIM 2026")
    r_rw = rec_svc.reconcile_exported_draft_sent(rw_msg, folder_role="sent")
    assert r_rw.external_sent_status == "reconciliation_required"
    assert sent_match_env["repo"].get_draft("drf_rw").external_sent_status == "reconciliation_required"

    # Two conflicting drafts with same Message-ID -> reconciliation_required
    d2 = _export_draft(sent_match_env, "drf_dup1", account_id="acc_info_it", recipient="dup@matchtest.it")
    d3 = _export_draft(sent_match_env, "drf_dup2", account_id="acc_info_it", recipient="dup@matchtest.it")
    with sqlite3.connect(sent_match_env["db_path"]) as conn:
        conn.execute(
            "UPDATE mailbox_drafts SET exported_rfc_message_id = ? WHERE draft_id IN ('drf_dup1', 'drf_dup2')",
            ("<shared-id@pybim.it>",),
        )
    r_conf = rec_svc.reconcile_exported_draft_sent(
        _sent_msg("acc_info_it", "<shared-id@pybim.it>", to_addr="dup@matchtest.it"),
        folder_role="sent",
    )
    assert r_conf.external_sent_status == "reconciliation_required"
    assert set(r_conf.competing_draft_ids) == {"drf_dup1", "drf_dup2"}


def test_04_pre_g2a_exported_draft_missing_frozen_identity_fails_closed(sent_match_env):
    # Simulate pre-G2A exported draft (like live acceptance drafts) with NULL exported_to_addresses_json
    d = _export_draft(sent_match_env, "drf_legacy_exp", account_id="acc_info_it", recipient="legacy@matchtest.it")
    with sqlite3.connect(sent_match_env["db_path"]) as conn:
        conn.execute(
            "UPDATE mailbox_drafts SET exported_to_addresses_json = NULL, external_sent_status = 'not_applicable' WHERE draft_id = 'drf_legacy_exp'"
        )

    # Idempotent migration backfills external_sent_status='exported' without overwriting NULL frozen field
    res1 = sent_match_env["repo"].apply_migrations()
    res2 = sent_match_env["repo"].apply_migrations()
    assert res1["success"] and res2["success"]
    subprocess.run(
        [sys.executable, "scripts/migrate_outbound_queue.py", "--db-path", sent_match_env["db_path"]],
        check=True, capture_output=True, text=True,
    )
    migrated = sent_match_env["repo"].get_draft("drf_legacy_exp")
    assert migrated.external_sent_status == "exported"

    # Matching fails closed because frozen recipient identity is absent
    rec_svc = MailboxReconciliationService(mailbox_repo=sent_match_env["repo"])
    r = rec_svc.reconcile_exported_draft_sent(
        _sent_msg("acc_info_it", d.exported_rfc_message_id, to_addr="legacy@matchtest.it"),
        folder_role="sent",
    )
    assert r.external_sent_status == "reconciliation_required"
    assert "schema gap" in r.evidence.lower()


def test_05_standalone_sent_message_leaves_crm_untouched(sent_match_env):
    rec_svc = MailboxReconciliationService(mailbox_repo=sent_match_env["repo"])
    r = rec_svc.reconcile_exported_draft_sent(
        _sent_msg("acc_info_com", "<standalone-test@pybim.com>", to_addr="nobody@random.it", subject="Test"),
        folder_role="sent",
    )
    assert r.external_sent_status == "unmatched"
    # Standalone exported draft (candidate_id=None) confirms Sent without touching CRM
    st_draft = _export_draft(sent_match_env, "drf_standalone", account_id="acc_info_com", recipient="nobody@random.it", candidate_id=None)
    r_st = rec_svc.reconcile_exported_draft_sent(
        _sent_msg("acc_info_com", st_draft.exported_rfc_message_id, to_addr="nobody@random.it"),
        folder_role="sent",
    )
    assert r_st.external_sent_status == "sent_confirmed"
    assert r_st.reconciled_outreach_log_id is None
    with sqlite3.connect(sent_match_env["db_path"]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM manual_outreach_log").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM historical_outreach_events").fetchone()[0] == 0


def test_06_changed_business_recipient_interrupted_recovery_and_duplicate_outreach_guard(sent_match_env):
    from sales_engine.inbox.draft_export_service import DraftExportError

    rec_svc = MailboxReconciliationService(mailbox_repo=sent_match_env["repo"])

    # 1. Conflicting extra To recipient must fail closed (never auto-project on 1-address overlap)
    d_extra = _export_draft(sent_match_env, "drf_extra", account_id="acc_info_it", recipient="client@matchtest.it", candidate_id=sent_match_env["cid"])
    m_extra = _sent_msg("acc_info_it", d_extra.exported_rfc_message_id, to_addr="client@matchtest.it")
    m_extra.to_addresses = ["client@matchtest.it", "extra@other.it"]
    r_extra = rec_svc.reconcile_exported_draft_sent(m_extra, folder_role="sent")
    assert r_extra.external_sent_status == "reconciliation_required"
    with sqlite3.connect(sent_match_env["db_path"]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM manual_outreach_log").fetchone()[0] == 0

    # Discard d_extra before setting up interrupted projection recovery case
    with sqlite3.connect(sent_match_env["db_path"]) as conn:
        conn.execute("UPDATE mailbox_drafts SET draft_status='discarded' WHERE draft_id='drf_extra'")

    # 2. Interrupted projection recovery: sent_confirmed with NULL reconciled_outreach_log_id
    d_rec = _export_draft(sent_match_env, "drf_rec_proj", account_id="acc_info_com", recipient="client@matchtest.it", candidate_id=sent_match_env["cid"])
    with sqlite3.connect(sent_match_env["db_path"]) as conn:
        conn.execute(
            "UPDATE mailbox_drafts SET external_sent_status='sent_confirmed', reconciled_sent_message_id='msg_rec_1', reconciled_sent_at_utc='2026-12-09T15:00:00+00:00', reconciled_outreach_log_id=NULL WHERE draft_id='drf_rec_proj'"
        )
    r_rec = rec_svc.reconcile_exported_draft_sent(
        _sent_msg("acc_info_com", d_rec.exported_rfc_message_id, to_addr="client@matchtest.it", msg_id="msg_rec_1", date_utc="2026-12-09T15:00:00+00:00"),
        folder_role="sent",
    )
    assert r_rec.external_sent_status == "sent_confirmed"
    assert r_rec.reconciled_outreach_log_id is not None

    # 3. Duplicate cold outreach sibling export & internal scheduling blocked
    sent_match_env["repo"].save_draft(
        MailboxDraftRecord(
            draft_id="drf_sib_cold",
            account_id="acc_info_it",
            sender_email="info@pybim.it",
            signature_select="auto",
            to_addresses=["client@matchtest.it"],
            subject="Cold duplicate",
            body_plain_text="Body",
            candidate_id=sent_match_env["cid"],
            draft_status="ready_to_schedule",
            created_by="admin",
            updated_by="admin",
            version=1,
        )
    )
    svc = RegisterItDraftExportService(
        db_path=sent_match_env["db_path"],
        credential_store=_FakeCreds(),
        imap_client_factory=lambda acc, pwd: _FakeIMAPClient(),
    )
    with pytest.raises(DraftExportError, match="Duplicate outreach blocked"):
        svc.export_draft_to_register_it("drf_sib_cold", operator_username="admin")
    with pytest.raises(ValueError, match="sibling draft"):
        sent_match_env["repo"].schedule_draft(
            "drf_sib_cold",
            scheduled_for_utc="2026-12-20T10:00:00Z",
            scheduled_local_date="2026-12-20",
            scheduled_local_time="11:00",
            scheduled_timezone="Europe/Rome",
            operator_username="admin",
        )
