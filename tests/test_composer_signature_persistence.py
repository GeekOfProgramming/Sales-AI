import re
import sqlite3
import pytest

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany, CompanyTier
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.models import MailboxAccountRecord
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture
def composer_env(tmp_path, monkeypatch):
    db_path = tmp_path / "composer_sig_test.db"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_path))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_path))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_path))
    monkeypatch.setenv("SALESAI_OPERATIONAL_DB_PATH", str(db_path))
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")

    cstore = CandidateStore(db_path=str(db_path))
    cid = "cand:domain:composertest.it"
    cstore.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Composer Test S.r.l.",
            normalized_company_name="composer test srl",
            company_domain="composertest.it",
            country="Italy",
            city="Bolzano",
            company_tier=CompanyTier.tier_1,
        )
    )
    cstore.save_contact(
        {
            "contact_id": "contact:info@composertest.it",
            "work_email": "info@composertest.it",
            "full_name": "Marco Test",
            "email_status": "verified",
            "email_confidence": 100,
        },
        candidate_id=cid,
    )

    repo = MailboxRepository(db_path=str(db_path))
    repo.apply_migrations()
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

    return {
        "db_path": db_path,
        "repo": repo,
        "candidate_id": cid,
        "contact_id": "contact:info@composertest.it",
    }


def _extract_selected_option(html: str, select_id: str) -> str:
    m = re.search(rf'<select[^>]*id="{select_id}"[^>]*>(.*?)</select>', html, re.DOTALL)
    assert m, f"Select '{select_id}' not found in HTML"
    opt = re.search(r'<option\s+value="([^"]+)"[^>]*\bselected\b', m.group(1))
    assert opt, f"No selected option found in '{select_id}'"
    return opt.group(1)


def test_01_explicit_signature_and_sender_persist_across_save_reopen_and_edit(composer_env):
    repo: MailboxRepository = composer_env["repo"]
    cid = composer_env["candidate_id"]
    cont_id = composer_env["contact_id"]

    with open_authenticated_test_client(composer_env["db_path"]) as sess:
        # 1. Create draft with acc_info_com and explicit info-it signature
        resp1 = sess.client.post(
            "/sales/mail-operations/compose/save",
            data=sess.csrf_form({
                "account_id": "acc_info_com",
                "signature_select": "info-it",
                "to_addresses": "info@composertest.it",
                "subject": "Initial Subject",
                "body_plain_text": "Initial user body content.",
                "body_html": "<p>Initial user body content.</p>",
                "candidate_id": cid,
                "contact_id": cont_id,
                "version": "1",
                "action_type": "save",
            }),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert resp1.status_code == 303
        loc1 = resp1.headers["location"]
        m_id = re.search(r"draft_id=([^&]+)", loc1)
        assert m_id
        draft_id = m_id.group(1)

        saved1 = repo.get_draft(draft_id)
        assert saved1 is not None
        assert saved1.account_id == "acc_info_com"
        assert saved1.sender_email == "info@pybim.com"
        assert saved1.signature_select == "info-it"
        assert saved1.version == 1
        assert saved1.candidate_id == cid
        assert saved1.contact_id == cont_id

        # 2. Reopen draft: both sender and explicit signature remain selected
        get1 = sess.client.get(f"/sales/mail-operations/compose?draft_id={draft_id}")
        assert get1.status_code == 200
        assert _extract_selected_option(get1.text, "account_id") == "acc_info_com"
        assert _extract_selected_option(get1.text, "signature_select") == "info-it"

        # 3. Edit draft: switch sender to acc_info_it and signature to 'none', update body
        resp2 = sess.client.post(
            "/sales/mail-operations/compose/save",
            data=sess.csrf_form({
                "draft_id": draft_id,
                "account_id": "acc_info_it",
                "signature_select": "none",
                "to_addresses": "info@composertest.it",
                "subject": "Updated Subject",
                "body_plain_text": "Updated user body content.",
                "body_html": "<p>Updated user body content.</p>",
                "candidate_id": cid,
                "contact_id": cont_id,
                "version": str(saved1.version),
                "action_type": "save",
            }),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert resp2.status_code == 303

        saved2 = repo.get_draft(draft_id)
        assert saved2.account_id == "acc_info_it"
        assert saved2.sender_email == "info@pybim.it"
        assert saved2.signature_select == "none"
        assert saved2.version == 2
        assert saved2.subject == "Updated Subject"
        assert saved2.body_plain_text == "Updated user body content."
        assert saved2.candidate_id == cid
        assert saved2.contact_id == cont_id

        get2 = sess.client.get(f"/sales/mail-operations/compose?draft_id={draft_id}")
        assert get2.status_code == 200
        assert _extract_selected_option(get2.text, "account_id") == "acc_info_it"
        assert _extract_selected_option(get2.text, "signature_select") == "none"

        # 4. Duplicate draft preserves signature_select
        dup = repo.duplicate_draft(draft_id, operator_username="op")
        assert dup is not None
        assert dup.signature_select == "none"
        assert dup.account_id == "acc_info_it"


def test_02_auto_signature_persists_and_invalid_signature_rejected(composer_env):
    repo: MailboxRepository = composer_env["repo"]

    with open_authenticated_test_client(composer_env["db_path"]) as sess:
        resp = sess.client.post(
            "/sales/mail-operations/compose/save",
            data=sess.csrf_form({
                "account_id": "acc_info_it",
                "signature_select": "auto",
                "to_addresses": "info@composertest.it",
                "subject": "Auto Sig Subject",
                "body_plain_text": "Auto signature body.",
                "version": "1",
                "action_type": "save",
            }),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        draft_id = re.search(r"draft_id=([^&]+)", resp.headers["location"]).group(1)

        saved = repo.get_draft(draft_id)
        assert saved.account_id == "acc_info_it"
        assert saved.signature_select == "auto"

        get_page = sess.client.get(f"/sales/mail-operations/compose?draft_id={draft_id}")
        assert get_page.status_code == 200
        assert _extract_selected_option(get_page.text, "account_id") == "acc_info_it"
        assert _extract_selected_option(get_page.text, "signature_select") == "auto"

        # Invalid signature selection rejected with HTTP 400
        bad_resp = sess.client.post(
            "/sales/mail-operations/compose/save",
            data=sess.csrf_form({
                "draft_id": draft_id,
                "account_id": "acc_info_it",
                "signature_select": "bogus_sig",
                "to_addresses": "info@composertest.it",
                "subject": "Bad Sig",
                "body_plain_text": "Body",
                "version": str(saved.version),
                "action_type": "save",
            }),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert bad_resp.status_code == 400
