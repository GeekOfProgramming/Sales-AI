import pytest

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany, CompanyTier
from sales_engine.inbox.draft_export_service import (
    DraftExportError,
    DraftExportUncertainError,
    RegisterItDraftExportService,
)
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.models import MailboxAccountRecord, MailboxDraftRecord
from sales_engine.sending.outbound_queue_store import OutboundQueueStore
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture
def ui_export_env(tmp_path, monkeypatch):
    db_path = tmp_path / "composer_export_ui.db"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_path))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_path))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_path))
    monkeypatch.setenv("SALESAI_OPERATIONAL_DB_PATH", str(db_path))
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    monkeypatch.delenv("REGISTER_IT_DRAFT_EXPORT_ENABLED", raising=False)

    cstore = CandidateStore(db_path=str(db_path))
    cid = "cand:domain:exporttest.it"
    cstore.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Export Test S.r.l.",
            normalized_company_name="export test srl",
            company_domain="exporttest.it",
            country="Italy",
            city="Bolzano",
            company_tier=CompanyTier.tier_1,
        )
    )

    repo = MailboxRepository(db_path=str(db_path))
    repo.apply_migrations()
    OutboundQueueStore(db_path=str(db_path)).apply_schema()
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
    return {"db_path": db_path, "repo": repo, "candidate_id": cid}


def _save_draft(repo: MailboxRepository, draft_id: str, account_id: str = "acc_info_it", candidate_id=None, status: str = "ready_to_schedule"):
    sender = "info@pybim.it" if account_id == "acc_info_it" else "info@pybim.com"
    return repo.save_draft(
        MailboxDraftRecord(
            draft_id=draft_id,
            account_id=account_id,
            sender_email=sender,
            signature_select="auto",
            to_addresses=["cliente@exporttest.it"],
            subject="Test Register.it Export",
            body_plain_text="Hello from Sales-AI",
            body_html_sanitized="<p>Hello from Sales-AI</p>",
            candidate_id=candidate_id,
            draft_status=status,
            created_by="admin",
            updated_by="admin",
            version=1,
        )
    )


def test_01_auth_csrf_and_feature_gate_default_disabled(ui_export_env, monkeypatch):
    repo = ui_export_env["repo"]
    _save_draft(repo, "drf_gate")

    with open_authenticated_test_client(ui_export_env["db_path"]) as sess:
        from fastapi.testclient import TestClient
        from backend.main import app
        with TestClient(app) as unauth_client:
            r_unauth = unauth_client.post(
                "/sales/mail-operations/compose/export-draft",
                data={"draft_id": "drf_gate", "version": "1", "confirmation": "confirmed"},
                follow_redirects=False,
            )
            assert r_unauth.status_code in (303, 401, 403)

        # Missing CSRF rejected
        r_nocsrf = sess.client.post(
            "/sales/mail-operations/compose/export-draft",
            data={"draft_id": "drf_gate", "version": "1", "confirmation": "confirmed"},
            follow_redirects=False,
        )
        assert r_nocsrf.status_code == 403

        # Disabled feature gate returns 403 even when SMTP flags remain false
        r_gate = sess.client.post(
            "/sales/mail-operations/compose/export-draft",
            data=sess.csrf_form({"draft_id": "drf_gate", "version": "1", "confirmation": "confirmed"}),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert r_gate.status_code == 403
        assert "REGISTER_IT_DRAFT_EXPORT_ENABLED=false" in r_gate.text

        # Composer UI shows disabled button when feature gate is off
        page = sess.client.get("/sales/mail-operations/compose?draft_id=drf_gate")
        assert page.status_code == 200
        assert 'id="btn-export-register-it"' in page.text
        assert "Disabled" in page.text


def test_02_confirmation_and_stale_version_validation(ui_export_env, monkeypatch):
    monkeypatch.setenv("REGISTER_IT_DRAFT_EXPORT_ENABLED", "true")
    repo = ui_export_env["repo"]
    d = _save_draft(repo, "drf_ver")
    d.subject = "Updated v2"
    repo.save_draft(d)  # version is now 2

    with open_authenticated_test_client(ui_export_env["db_path"]) as sess:
        r_noconf = sess.client.post(
            "/sales/mail-operations/compose/export-draft",
            data=sess.csrf_form({"draft_id": "drf_ver", "version": "2"}),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert r_noconf.status_code == 400

        r_stale = sess.client.post(
            "/sales/mail-operations/compose/export-draft",
            data=sess.csrf_form({"draft_id": "drf_ver", "version": "1", "confirmation": "confirmed"}),
            headers={**sess.csrf_headers(), "Accept": "application/json"},
            follow_redirects=False,
        )
        assert r_stale.status_code == 409


@pytest.mark.parametrize("account_id", ["acc_info_it", "acc_info_com"])
def test_03_export_success_ui_ownership_and_schedule_rejection(ui_export_env, monkeypatch, account_id):
    monkeypatch.setenv("REGISTER_IT_DRAFT_EXPORT_ENABLED", "true")
    repo = ui_export_env["repo"]
    _save_draft(repo, f"drf_ok_{account_id}", account_id=account_id, candidate_id=ui_export_env["candidate_id"])

    def _mock_export(self, draft_id, operator_username="admin", expected_version=None):
        reserved = self.repo.reserve_draft_export(
            draft_id=draft_id,
            expected_version=expected_version,
            account_id=account_id,
            rfc_message_id=f"<{draft_id}@pybim.it>",
            content_sha256="abc123",
            operator_username=operator_username,
        )
        finalized = self.repo.finalize_draft_export(
            draft_id,
            export_status="exported",
            operator_username=operator_username,
            remote_folder="Bozze",
            imap_uid="501",
            imap_uidvalidity=9991,
            exported_version=reserved.version,
            exported_at_utc="2026-12-09T11:00:00+00:00",
            preserve_external_ownership=True,
        )
        return {"success": True, "action": "EXPORTED", "draft": finalized}

    monkeypatch.setattr(RegisterItDraftExportService, "export_draft_to_register_it", _mock_export)

    with open_authenticated_test_client(ui_export_env["db_path"]) as sess:
        resp = sess.client.post(
            "/sales/mail-operations/compose/export-draft",
            data=sess.csrf_form({"draft_id": f"drf_ok_{account_id}", "version": "1", "confirmation": "confirmed"}),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "exported=true" in resp.headers["location"]

        # Composer UI reflects exported status, REGISTER_IT_EXTERNAL, folder, webmail link, and hides internal schedule
        comp = sess.client.get(f"/sales/mail-operations/compose?draft_id=drf_ok_{account_id}&exported=true")
        assert comp.status_code == 200
        assert "exported" in comp.text
        assert "REGISTER_IT_EXTERNAL" in comp.text
        assert "Bozze" in comp.text
        assert "https://webmail.register.it/" in comp.text
        assert 'id="btn-open-schedule-modal"' not in comp.text
        assert 'id="btn-export-register-it"' not in comp.text

        # Drafts Management UI shows export status & ownership and hides Schedule button
        drafts_page = sess.client.get("/sales/mail-operations/drafts")
        assert drafts_page.status_code == 200
        assert "REGISTER_IT_EXTERNAL" in drafts_page.text
        assert "exported" in drafts_page.text
        assert f"draft_id=drf_ok_{account_id}&open_schedule=1" not in drafts_page.text

        # Internal scheduling POST must fail closed
        sched_resp = sess.client.post(
            "/sales/mail-operations/compose/schedule",
            data=sess.csrf_form({
                "draft_id": f"drf_ok_{account_id}",
                "send_date": "2026-12-20",
                "send_time": "10:00",
                "confirmation": "confirmed",
                "version": "1",
            }),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert sched_resp.status_code == 400
        assert OutboundQueueStore(db_path=str(ui_export_env["db_path"])).get_job_by_draft_id(f"drf_ok_{account_id}") is None


def test_04_uncertain_failure_ui_and_sibling_draft_outreach_guard(ui_export_env, monkeypatch):
    monkeypatch.setenv("REGISTER_IT_DRAFT_EXPORT_ENABLED", "true")
    repo = ui_export_env["repo"]
    _save_draft(repo, "drf_unc_ui", candidate_id=ui_export_env["candidate_id"])
    _save_draft(repo, "drf_sibling", candidate_id=ui_export_env["candidate_id"])

    def _mock_uncertain(self, draft_id, operator_username="admin", expected_version=None):
        self.repo.reserve_draft_export(
            draft_id=draft_id,
            expected_version=expected_version,
            account_id="acc_info_it",
            rfc_message_id="<unc@pybim.it>",
            content_sha256="def456",
            operator_username=operator_username,
        )
        self.repo.finalize_draft_export(
            draft_id,
            export_status="export_uncertain",
            operator_username=operator_username,
            remote_folder="Drafts",
            error_message="Uncertain IMAP APPEND outcome: timeout",
            preserve_external_ownership=True,
        )
        raise DraftExportUncertainError("Uncertain IMAP APPEND outcome")

    monkeypatch.setattr(RegisterItDraftExportService, "export_draft_to_register_it", _mock_uncertain)

    with open_authenticated_test_client(ui_export_env["db_path"]) as sess:
        r_unc = sess.client.post(
            "/sales/mail-operations/compose/export-draft",
            data=sess.csrf_form({"draft_id": "drf_unc_ui", "version": "1", "confirmation": "confirmed"}),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert r_unc.status_code == 303
        assert "export_uncertain=true" in r_unc.headers["location"]

        comp = sess.client.get("/sales/mail-operations/compose?draft_id=drf_unc_ui&export_uncertain=true")
        assert comp.status_code == 200
        assert "export_uncertain" in comp.text
        assert "REGISTER_IT_EXTERNAL" in comp.text
        assert 'id="btn-export-register-it"' not in comp.text

        # Sibling draft for the same candidate_id cannot be scheduled internally
        sched_sib = sess.client.post(
            "/sales/mail-operations/compose/schedule",
            data=sess.csrf_form({
                "draft_id": "drf_sibling",
                "send_date": "2026-12-20",
                "send_time": "10:00",
                "confirmation": "confirmed",
                "version": "1",
            }),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert sched_sib.status_code == 400
        assert "sibling draft" in sched_sib.text.lower()


@pytest.mark.parametrize("bad_flag", ["", "invalid", "2", "off", "false"])
def test_05_malformed_export_gate_stays_disabled_and_ui_has_unsaved_guard(ui_export_env, monkeypatch, bad_flag):
    repo = ui_export_env["repo"]
    _save_draft(repo, "drf_badflag")
    monkeypatch.setenv("REGISTER_IT_DRAFT_EXPORT_ENABLED", bad_flag)

    with open_authenticated_test_client(ui_export_env["db_path"]) as sess:
        r = sess.client.post(
            "/sales/mail-operations/compose/export-draft",
            data=sess.csrf_form({"draft_id": "drf_badflag", "version": "1", "confirmation": "confirmed"}),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert r.status_code == 403

        page = sess.client.get("/sales/mail-operations/compose?draft_id=drf_badflag")
        assert page.status_code == 200
        assert "_composerDirtyForExport" in page.text
        assert "Unsaved editor changes detected" in page.text


def test_06_error_sanitization_and_all_signature_modes_no_dup(ui_export_env, monkeypatch):
    import email
    from email.policy import default as default_policy
    from sales_engine.inbox.signatures import SIGNATURES_REGISTRY
    from tests.test_register_it_draft_export import _FakeCredentialStore, _FakeIMAPClient

    monkeypatch.setenv("REGISTER_IT_DRAFT_EXPORT_ENABLED", "true")
    repo = ui_export_env["repo"]

    # 1. Credential-like tokens in error messages are redacted in redirect URL
    def _mock_err(self, draft_id, operator_username="admin", expected_version=None):
        raise DraftExportError("IMAP failed password=SuperSecret123 token=tok_999")

    _save_draft(repo, "drf_err_red", account_id="acc_info_it")
    monkeypatch.setattr(RegisterItDraftExportService, "export_draft_to_register_it", _mock_err)
    with open_authenticated_test_client(ui_export_env["db_path"]) as sess:
        resp = sess.client.post(
            "/sales/mail-operations/compose/export-draft",
            data=sess.csrf_form({"draft_id": "drf_err_red", "version": "1", "confirmation": "confirmed"}),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "SuperSecret123" not in resp.headers["location"]
        assert "tok_999" not in resp.headers["location"]
        assert "REDACTED" in resp.headers["location"]

    # 2. auto & none signature modes + no duplicate signature
    monkeypatch.undo()
    for sig_mode in ("auto", "none"):
        did = f"drf_sig_{sig_mode}"
        repo.save_draft(
            MailboxDraftRecord(
                draft_id=did,
                account_id="acc_info_it",
                sender_email="info@pybim.it",
                signature_select=sig_mode,
                to_addresses=["cliente@exporttest.it"],
                subject="Sig check",
                body_plain_text="Body\n\n" + SIGNATURES_REGISTRY["info@pybim.it"]["plain"],
                body_html_sanitized="<p>Body</p>",
                draft_status="draft",
                created_by="admin",
                updated_by="admin",
                version=1,
            )
        )
        fake_imap = _FakeIMAPClient()
        svc = RegisterItDraftExportService(
            db_path=str(ui_export_env["db_path"]),
            credential_store=_FakeCredentialStore(),
            imap_client_factory=lambda acc, pwd: fake_imap,
        )
        svc.export_draft_to_register_it(did, operator_username="admin")
        msg = email.message_from_bytes(fake_imap.appends[0]["message"], policy=default_policy)
        plain = msg.get_body(preferencelist=("plain",)).get_content()
        if sig_mode == "auto":
            assert plain.count(SIGNATURES_REGISTRY["info@pybim.it"]["plain"]) == 1
        else:
            assert SIGNATURES_REGISTRY["info@pybim.it"]["plain"] not in plain

    # 3. Failed search after APPEND timeout stays EXPORT_UNCERTAIN
    repo.save_draft(
        MailboxDraftRecord(
            draft_id="drf_search_fail",
            account_id="acc_info_com",
            sender_email="info@pybim.com",
            signature_select="auto",
            to_addresses=["cliente@exporttest.it"],
            subject="Search fail",
            body_plain_text="Body",
            draft_status="draft",
            created_by="admin",
            updated_by="admin",
            version=1,
        )
    )
    calls = {"u": 0}

    class _FailPostSearchIMAP(_FakeIMAPClient):
        def uid(self, cmd, arg1, query):
            calls["u"] += 1
            if calls["u"] == 1:
                return "OK", [b""]
            raise TimeoutError("SEARCH failed after APPEND")

    svc_fail = RegisterItDraftExportService(
        db_path=str(ui_export_env["db_path"]),
        credential_store=_FakeCredentialStore(),
        imap_client_factory=lambda acc, pwd: _FailPostSearchIMAP(append_exc=TimeoutError("APPEND timeout")),
    )
    with pytest.raises(DraftExportUncertainError):
        svc_fail.export_draft_to_register_it("drf_search_fail", operator_username="admin")
    assert repo.get_draft("drf_search_fail").export_status == "export_uncertain"
    assert repo.get_draft("drf_search_fail").delivery_ownership == "REGISTER_IT_EXTERNAL"

