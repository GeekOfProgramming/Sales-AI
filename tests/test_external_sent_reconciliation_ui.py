import sqlite3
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
from tests.support.authenticated_client import open_authenticated_test_client


class _FakeIMAP:
    def list(self):
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Drafts) "/" "Drafts"',
            b'(\\HasNoChildren \\Sent) "/" "Sent"',
        ]

    def select(self, folder, readonly=False):
        return "OK", [b"1"]

    def status(self, folder, item):
        return "OK", [f'"{folder}" (UIDVALIDITY 88001)'.encode("ascii")]

    def uid(self, cmd, arg1, query):
        return "OK", [b""]

    def append(self, folder, flags, dt, msg):
        return "OK", [b"[APPENDUID 88001 301] APPEND completed"]

    def logout(self):
        return "BYE", [b"ok"]


class _FakeCreds:
    def get_credential(self, ref):
        return f"secret_{ref}"


@pytest.fixture
def reconcil_ui_env(tmp_path, monkeypatch):
    db_path = tmp_path / "reconcil_ui.db"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_path))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_path))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_path))
    monkeypatch.setenv("SALESAI_OPERATIONAL_DB_PATH", str(db_path))
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")

    cstore = CandidateStore(db_path=str(db_path))
    cid = "cand:domain:reconcilui.it"
    cstore.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Reconcil UI S.r.l.",
            normalized_company_name="reconcil ui srl",
            company_domain="reconcilui.it",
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
    return {"db_path": db_path, "repo": repo, "cid": cid}


def _export_and_seed_sent(env, draft_id, *, account_id="acc_info_it", candidate_id=None, rfc_override=None, to_addr="client@reconcilui.it"):
    repo: MailboxRepository = env["repo"]
    sender = "info@pybim.it" if account_id == "acc_info_it" else "info@pybim.com"
    repo.save_draft(
        MailboxDraftRecord(
            draft_id=draft_id,
            account_id=account_id,
            sender_email=sender,
            signature_select="auto",
            to_addresses=[to_addr],
            subject="Proposta BIM UI",
            body_plain_text="Body test",
            candidate_id=candidate_id,
            draft_status="draft",
            created_by="admin",
            updated_by="admin",
            version=1,
        )
    )
    exp = RegisterItDraftExportService(
        db_path=str(env["db_path"]),
        credential_store=_FakeCreds(),
        imap_client_factory=lambda acc, pwd: _FakeIMAP(),
    ).export_draft_to_register_it(draft_id, operator_username="admin")["draft"]

    sent_msg = MailboxMessageRecord(
        message_id=f"msg_{draft_id}",
        account_id=account_id,
        folder_id=f"fld_{account_id}_sent",
        imap_uid="700",
        imap_uidvalidity=88001,
        rfc_message_id=rfc_override or exp.exported_rfc_message_id,
        from_address=sender,
        to_addresses=[to_addr],
        subject="Proposta BIM UI",
        date_utc="2026-12-09T16:00:00+00:00",
        direction="outbound",
        body_plain_text="Body test",
    )
    repo.save_message(sent_msg)
    return exp, sent_msg


def test_01_ui_renders_all_external_statuses_and_evidence(reconcil_ui_env):
    repo: MailboxRepository = reconcil_ui_env["repo"]
    exp, sent_msg = _export_and_seed_sent(reconcil_ui_env, "drf_ui_conf", candidate_id=reconcil_ui_env["cid"])

    with open_authenticated_test_client(reconcil_ui_env["db_path"]) as sess:
        # Before reconciliation: exported != sent_confirmed
        comp_before = sess.client.get("/sales/mail-operations/compose?draft_id=drf_ui_conf")
        assert comp_before.status_code == 200
        assert "export: exported" in comp_before.text
        assert "ext_sent: exported" in comp_before.text
        assert "Not sent-confirmed" in comp_before.text

        # After reconciliation: sent_confirmed + CRM Synced + Sent timestamp
        MailboxReconciliationService(mailbox_repo=repo).reconcile_exported_draft_sent(sent_msg, folder_role="sent")
        comp_after = sess.client.get("/sales/mail-operations/compose?draft_id=drf_ui_conf")
        assert comp_after.status_code == 200
        assert "ext_sent: sent_confirmed" in comp_after.text
        assert "Synchronized" in comp_after.text
        assert "2026-12-09T16:00:00+00:00" in comp_after.text
        assert "msg_drf_ui_conf" in comp_after.text

        drafts_page = sess.client.get("/sales/mail-operations/drafts")
        assert drafts_page.status_code == 200
        assert "sent: sent_confirmed" in drafts_page.text
        assert "CRM Synced" in drafts_page.text


def test_02_operator_review_confirm_reject_and_legacy_no_crm(reconcil_ui_env):
    repo: MailboxRepository = reconcil_ui_env["repo"]
    exp, sent_msg = _export_and_seed_sent(
        reconcil_ui_env,
        "drf_ui_rev",
        candidate_id=reconcil_ui_env["cid"],
        rfc_override="<rewritten@register.it>",
    )
    MailboxReconciliationService(mailbox_repo=repo).reconcile_exported_draft_sent(sent_msg, folder_role="sent")
    assert repo.get_draft("drf_ui_rev").external_sent_status == "reconciliation_required"

    with open_authenticated_test_client(reconcil_ui_env["db_path"]) as sess:
        # Missing CSRF rejected
        r_nocsrf = sess.client.post(
            "/sales/mail-operations/drafts/review-external-sent",
            data={"draft_id": "drf_ui_rev", "decision": "confirm", "sent_message_id": sent_msg.message_id, "confirmation": "confirmed"},
            follow_redirects=False,
        )
        assert r_nocsrf.status_code == 403

        # Missing explicit confirmation rejected
        r_noconf = sess.client.post(
            "/sales/mail-operations/drafts/review-external-sent",
            data=sess.csrf_form({"draft_id": "drf_ui_rev", "decision": "confirm", "sent_message_id": sent_msg.message_id}),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert r_noconf.status_code == 400

        # Non-existent Sent message ID rejected
        r_badmsg = sess.client.post(
            "/sales/mail-operations/drafts/review-external-sent",
            data=sess.csrf_form({"draft_id": "drf_ui_rev", "decision": "confirm", "sent_message_id": "msg_fake", "confirmation": "confirmed"}),
            headers={**sess.csrf_headers(), "Accept": "application/json"},
            follow_redirects=False,
        )
        assert r_badmsg.status_code == 400

        # Reject preserves REGISTER_IT_EXTERNAL ownership
        r_rej = sess.client.post(
            "/sales/mail-operations/drafts/review-external-sent",
            data=sess.csrf_form({"draft_id": "drf_ui_rev", "decision": "reject", "confirmation": "confirmed"}),
            headers={**sess.csrf_headers(), "Accept": "application/json"},
            follow_redirects=False,
        )
        assert r_rej.status_code == 200
        assert r_rej.json()["delivery_ownership"] == "REGISTER_IT_EXTERNAL"
        assert repo.get_draft("drf_ui_rev").delivery_ownership == "REGISTER_IT_EXTERNAL"

        # Confirm with valid Sent message updates sent_confirmed & projects CRM once
        r_ok = sess.client.post(
            "/sales/mail-operations/drafts/review-external-sent",
            data=sess.csrf_form({"draft_id": "drf_ui_rev", "decision": "confirm", "sent_message_id": sent_msg.message_id, "confirmation": "confirmed"}),
            headers={**sess.csrf_headers(), "Accept": "application/json"},
            follow_redirects=False,
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["external_sent_status"] == "sent_confirmed"
        assert body["crm_projected"] is True
        assert body["reconciled_outreach_log_id"] is not None

        # Legacy export lacking frozen identity never auto-updates CRM even on manual confirm
        exp_leg, leg_msg = _export_and_seed_sent(
            reconcil_ui_env,
            "drf_leg_ui",
            account_id="acc_info_com",
            candidate_id=None,
            to_addr="legacy@reconcilui.it",
        )
        with sqlite3.connect(reconcil_ui_env["db_path"]) as conn:
            conn.execute("UPDATE mailbox_drafts SET exported_to_addresses_json = NULL WHERE draft_id='drf_leg_ui'")
        r_leg = sess.client.post(
            "/sales/mail-operations/drafts/review-external-sent",
            data=sess.csrf_form({"draft_id": "drf_leg_ui", "decision": "confirm", "sent_message_id": leg_msg.message_id, "confirmation": "confirmed"}),
            headers={**sess.csrf_headers(), "Accept": "application/json"},
            follow_redirects=False,
        )
        assert r_leg.status_code == 200
        assert r_leg.json()["legacy_frozen_identity_missing"] is True
        assert r_leg.json()["crm_projected"] is False


def test_03_sync_now_recovers_pending_crm_projection_idempotently(reconcil_ui_env, monkeypatch):
    from sales_engine.inbox.scheduled_sync import ScheduledSyncRunner

    exp, sent_msg = _export_and_seed_sent(reconcil_ui_env, "drf_sync_rec", candidate_id=reconcil_ui_env["cid"])

    # Simulate interrupted CRM projection: sent_confirmed with NULL reconciled_outreach_log_id
    with sqlite3.connect(reconcil_ui_env["db_path"]) as conn:
        conn.execute(
            "UPDATE mailbox_drafts SET external_sent_status='sent_confirmed', reconciled_sent_message_id=?, reconciled_sent_at_utc='2026-12-09T16:00:00+00:00', reconciled_outreach_log_id=NULL WHERE draft_id='drf_sync_rec'",
            (sent_msg.message_id,),
        )

    # Mock IMAP sync_account_folders to return no new messages (already ingested)
    from sales_engine.inbox.sync_service import MailboxSyncOrchestrator
    monkeypatch.setattr(
        MailboxSyncOrchestrator,
        "sync_account_folders",
        lambda self, account, **kw: {"account_id": account.account_id, "total_messages_ingested": 0, "total_messages_deferred": 0, "errors": []},
    )

    with open_authenticated_test_client(reconcil_ui_env["db_path"]) as sess:
        r1 = sess.client.post("/sales/mail-operations/sync-now", headers=sess.csrf_headers())
        assert r1.status_code == 200
        ext1 = r1.json()["external_reconciliation"]
        assert ext1["external_sent_confirmed"] == 1
        assert ext1["crm_records_synchronized"] == 1
        assert ext1["crm_projection_pending"] == 0

        # Repeated Sync Now remains idempotent (still 1 outreach log)
        r2 = sess.client.post("/sales/mail-operations/sync-now", headers=sess.csrf_headers())
        assert r2.status_code == 200
        with sqlite3.connect(reconcil_ui_env["db_path"]) as conn:
            assert conn.execute("SELECT COUNT(*) FROM manual_outreach_log").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM historical_outreach_events").fetchone()[0] == 1


def test_04_rejects_historical_timestamp_duplicate_assignment_and_rolls_back_atomically(reconcil_ui_env, monkeypatch):
    repo: MailboxRepository = reconcil_ui_env["repo"]

    # 1. Historical Sent message predating export must be rejected in operator review
    exp1, msg1 = _export_and_seed_sent(
        reconcil_ui_env,
        "drf_hist_ts",
        candidate_id=reconcil_ui_env["cid"],
        rfc_override="<rewritten-ts@register.it>",
    )
    old_msg = MailboxMessageRecord(
        message_id="msg_old_historical",
        account_id="acc_info_it",
        folder_id="fld_acc_info_it_sent",
        imap_uid="12",
        imap_uidvalidity=88001,
        rfc_message_id="<old-hist@pybim.it>",
        from_address="info@pybim.it",
        to_addresses=["client@reconcilui.it"],
        subject="Proposta BIM UI",
        date_utc="2025-01-01T10:00:00+00:00",
        direction="outbound",
        body_plain_text="Old email",
    )
    repo.save_message(old_msg)

    svc = MailboxReconciliationService(mailbox_repo=repo)
    with pytest.raises(ValueError, match="precedes draft export timestamp"):
        svc.resolve_external_sent_review(
            "drf_hist_ts", decision="confirm", sent_message_id="msg_old_historical", operator_username="admin"
        )

    # 2. Atomic rollback on injected projection failure (zero partial manual_outreach_log rows)
    def _boom(*args, **kwargs):
        raise RuntimeError("Injected projection failure")

    monkeypatch.setattr(svc.cand_store, "mark_candidate_contacted", _boom)
    with pytest.raises(RuntimeError, match="Injected projection failure"):
        svc.resolve_external_sent_review(
            "drf_hist_ts", decision="confirm", sent_message_id=msg1.message_id, operator_username="admin"
        )
    with sqlite3.connect(reconcil_ui_env["db_path"]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM manual_outreach_log").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM historical_outreach_events").fetchone()[0] == 0

    # Recover cleanly once fault clears, and block assigning msg1 to a second draft
    monkeypatch.undo()
    # Reset drf_hist_ts to reconciliation_required (confirm had updated external_sent_status before rollback/separate repo call)
    repo.update_external_sent_reconciliation("drf_hist_ts", external_sent_status="reconciliation_required")
    ok = svc.resolve_external_sent_review(
        "drf_hist_ts", decision="confirm", sent_message_id=msg1.message_id, operator_username="admin"
    )
    assert ok["crm_projected"] is True

    # Stale re-review of already sent_confirmed draft rejected
    with pytest.raises(ValueError, match="already sent_confirmed"):
        svc.resolve_external_sent_review(
            "drf_hist_ts", decision="confirm", sent_message_id=msg1.message_id, operator_username="admin"
        )

    # Assigning msg1 to a second standalone draft must be rejected
    exp2, _ = _export_and_seed_sent(
        reconcil_ui_env,
        "drf_second_assign",
        account_id="acc_info_it",
        candidate_id=None,
        rfc_override="<other@register.it>",
    )
    with pytest.raises(ValueError, match="already confirmed for draft"):
        svc.resolve_external_sent_review(
            "drf_second_assign", decision="confirm", sent_message_id=msg1.message_id, operator_username="admin"
        )
