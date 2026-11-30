"""
tests/test_outreach_manual_dispatch_acceptance.py

Focused acceptance test suite for OUTREACH-02: Manual Dispatch End-to-End Acceptance.
Uses disposable SQLite databases and synthetic records to strictly verify:
1. End-to-End Manual Send:
   - Eligible candidate with verified contact.
   - Staging/Viewing draft does not mark sent.
   - Operator explicit manual dispatch POST (/sales/drafts/{draft_id}/log-manual-send).
   - Atomic update of candidate (contacted, cold_outreach_allowed=False, previous_outreach_detected=True).
   - Draft send_status updated to 'sent'.
   - Manual outreach log recorded with exact details.
   - Outreach status derived as SENT_MANUALLY_CONFIRMED.
   - Sent & History (/sales/sent) lists the entry.
2. Idempotency & Failure Safety:
   - Duplicate submissions do not duplicate logs or create misleading transitions.
   - Missing explicit confirmation rejects without mutation.
   - Draft revisions maintain integrity.
3. Suppression, DNC & Client Handoff:
   - Suppressed recipient/domain blocks non-retrospective manual dispatch.
   - Excluded/unqualified candidates block manual dispatch.
   - Gmail / mailto URL encoding and long-body safety fallback.
"""

import os
import urllib.parse
import pytest
from starlette.testclient import TestClient

from backend.main import app
from backend.schemas import ContactCandidate
from backend.sales_ui.router import get_console_services, derive_company_outreach_status, is_candidate_outreach_eligible
from sales_engine.candidates.models import CandidateCompany
from sales_engine.sending.schemas import StoredDraft
from sales_engine.sending.approval_service import compute_content_fingerprint
from sales_engine.sending.review_store import ReviewStore
from sales_engine.sending import SuppressionStore


from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture(autouse=True)
def isolated_manual_dispatch_db_env(tmp_path, monkeypatch):
    """Preliminary offline isolation: bind every test to a disposable tmp_path SQLite DB and disable live sending."""
    test_db = str(tmp_path / "manual_dispatch_isolated.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", test_db)
    monkeypatch.setenv("SALESAI_DB_PATH", test_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", test_db)
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    return test_db


@pytest.fixture
def auth_session(isolated_manual_dispatch_db_env):
    with open_authenticated_test_client(
        isolated_manual_dispatch_db_env,
        role="operator",
        login=True,
    ) as session:
        yield session


@pytest.fixture
def client(auth_session):
    return auth_session.client


@pytest.fixture
def csrf_setup(auth_session):
    return {
        "token": auth_session.csrf_token,
        "headers": auth_session.csrf_headers({"Origin": "http://testserver"}),
    }


def test_01_successful_manual_dispatch_e2e(client, csrf_setup):
    """End-to-End test:
    - Candidate with verified contact & approved draft.
    - Viewing draft never marks it sent.
    - Operator POST confirmation triggers manual log, draft update, and candidate state change.
    - Candidate is excluded from cold outreach.
    - Sent & History reflects the manual dispatch.
    """
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    rev_store: ReviewStore = svcs["rev_store"]

    cand_id = "cand:domain:acme-bim-studio.com"
    comp_domain = "acme-bim-studio.com"

    # 1. Setup eligible candidate
    cand = CandidateCompany(
        candidate_id=cand_id,
        canonical_domain=comp_domain,
        company_name="Acme BIM Studio",
        discovery_source="acceptance_test",
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        cold_outreach_allowed=True,
        historical_contact_status="uncontacted",
        previous_outreach_detected=False,
    )
    cand_store.save_candidate(cand)

    contact = ContactCandidate(
        contact_id="cnt:marco:acme",
        candidate_id=cand_id,
        full_name="Marco Rossi",
        work_email="marco.rossi@acme-bim-studio.com",
        job_title="BIM Director",
        email_status="verified",
        email_confidence=95,
    )
    cand_store.save_contact(contact, candidate_id=cand_id)

    # 2. Stage draft
    draft_id = "draft:manual:acme_bim_001"
    draft_dict = {
        "draft_id": draft_id,
        "revision": 1,
        "lead_id": cand_id,
        "contact_id": contact.contact_id,
        "recipient_name": "Marco Rossi",
        "recipient_title": "BIM Director",
        "recipient_email": "marco.rossi@acme-bim-studio.com",
        "sender_name": "Consulting Lead",
        "sender_email": "outreach@pybim-studio.it",
        "subject": "BIM Collaboration Inquiry - Acme BIM Studio",
        "body": "Gentile Marco, vorremmo esplorare una possibile sinergia sui progetti infrastrutturali BIM.",
        "service_used": "manual_staged",
        "approval_status": "approved",
        "send_status": "not_sent",
    }
    draft = StoredDraft(**draft_dict, content_hash=compute_content_fingerprint(draft_dict))
    rev_store.save_draft(draft)

    # Candidate should currently be eligible for outreach
    reloaded_cand = cand_store.get_candidate(cand_id)
    assert is_candidate_outreach_eligible(reloaded_cand) is True
    # Outreach status before sending is DRAFT_READY
    assert derive_company_outreach_status(reloaded_cand, drafts=[draft]) == "DRAFT_READY"

    # 3. Viewing draft detail MUST NEVER mark draft sent
    view_resp = client.get(f"/sales/drafts/{draft_id}")
    assert view_resp.status_code == 200
    assert "Marco Rossi" in view_resp.text
    assert "Open in Gmail Web" in view_resp.text
    # Check draft remains not_sent
    unchanged_draft = rev_store.get_draft(draft_id)
    assert unchanged_draft.send_status == "not_sent"

    # 4. Operator submits explicit Manual Dispatch Confirmation POST
    post_data = {
        "channel": "email",
        "confirm_external_transmission": "1",
        "external_ref": "GMAIL-THREAD-ACME-991",
        "operator_notes": "Sent via corporate Gmail; Marco confirmed as active contact.",
        "csrf_token": csrf_token,
    }
    dispatch_resp = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data=post_data,
        headers=headers,
        follow_redirects=False,
    )
    assert dispatch_resp.status_code == 303
    assert "successfully%20confirmed" in dispatch_resp.headers["location"].lower() or "confirmed" in dispatch_resp.headers["location"].lower()

    # 5. Verify Draft send_status updated to 'sent'
    sent_draft = rev_store.get_draft(draft_id)
    assert sent_draft.send_status == "sent"

    # 6. Verify Candidate State atomically updated
    updated_cand = cand_store.get_candidate(cand_id)
    assert updated_cand.historical_contact_status == "contacted"
    assert updated_cand.previous_outreach_detected is True
    assert updated_cand.cold_outreach_allowed is False
    assert is_candidate_outreach_eligible(updated_cand) is False

    # 7. Verify manual log entry created with accurate fields
    logs = rev_store.list_manual_outreach_logs(cand_id)
    assert len(logs) >= 1
    recent_log = logs[0]
    assert recent_log["draft_id"] == draft_id
    assert recent_log["recipient_email"] == "marco.rossi@acme-bim-studio.com"
    assert recent_log["recipient_name"] == "Marco Rossi"
    assert recent_log["subject"] == "BIM Collaboration Inquiry - Acme BIM Studio"
    assert recent_log["channel"] == "email"
    assert recent_log["external_ref"] == "GMAIL-THREAD-ACME-991"
    assert recent_log["confirmed_sent_externally"] == 1
    assert recent_log["logged_at"] is not None

    # 8. Derived company outreach status reflects SENT_MANUALLY_CONFIRMED
    assert derive_company_outreach_status(updated_cand, drafts=[sent_draft], manual_logs=logs) == "SENT_MANUALLY_CONFIRMED"

    # 9. Verify Sent & History UI view (/sales/sent) renders the confirmed manual log
    sent_view = client.get("/sales/sent")
    assert sent_view.status_code == 200
    assert "GMAIL-THREAD-ACME-991" in sent_view.text
    assert "marco.rossi@acme-bim-studio.com" in sent_view.text


def test_02_idempotency_duplicate_and_failure_safety(client, csrf_setup):
    """Verify duplicate submission safety, unconfirmed failure handling, and draft revision behavior."""
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    rev_store: ReviewStore = svcs["rev_store"]

    cand_id = "cand:domain:idempotent-test.it"
    comp_domain = "idempotent-test.it"

    cand = CandidateCompany(
        candidate_id=cand_id,
        canonical_domain=comp_domain,
        company_name="Idempotent Test Spa",
        qualification_outcome="qualified_for_enrichment",
        discovery_status="qualified",
        cold_outreach_allowed=True,
    )
    cand_store.save_candidate(cand)

    contact = ContactCandidate(
        contact_id="cnt:paolo:idempotent",
        candidate_id=cand_id,
        full_name="Paolo Banti",
        work_email="paolo@idempotent-test.it",
        email_status="verified",
    )
    cand_store.save_contact(contact, candidate_id=cand_id)

    draft_id = "draft:manual:idempotent_001"
    draft_dict = {
        "draft_id": draft_id,
        "revision": 1,
        "lead_id": cand_id,
        "contact_id": contact.contact_id,
        "recipient_name": "Paolo Banti",
        "recipient_email": "paolo@idempotent-test.it",
        "subject": "Proposta Consulenza BIM",
        "body": "Buongiorno Ing. Banti...",
        "approval_status": "approved",
        "send_status": "not_sent",
    }
    draft = StoredDraft(**draft_dict, content_hash=compute_content_fingerprint(draft_dict))
    rev_store.save_draft(draft)

    # 1. Failure Safety: POST without explicit confirmation checkbox
    unconfirmed_resp = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data={
            "channel": "email",
            # Missing confirm_external_transmission
            "external_ref": "REF-UNCONFIRMED",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert unconfirmed_resp.status_code == 303
    assert "error=" in unconfirmed_resp.headers["location"]
    assert "confirmation" in unconfirmed_resp.headers["location"].lower()

    # Verify no log created, draft not marked sent, candidate untouched
    assert len(rev_store.list_manual_outreach_logs(cand_id)) == 0
    assert rev_store.get_draft(draft_id).send_status == "not_sent"
    assert cand_store.get_candidate(cand_id).historical_contact_status != "contacted"

    # 2. First valid submission succeeds
    valid_resp = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "REF-UNIQUE-001",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert valid_resp.status_code == 303
    initial_logs = rev_store.list_manual_outreach_logs(cand_id)
    assert len(initial_logs) == 1

    # 3. Idempotent Repeated Submission: same draft and external_ref
    repeat_resp = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "REF-UNIQUE-001",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert repeat_resp.status_code == 303
    assert "duplicate" in repeat_resp.headers["location"].lower()
    # Log count must remain 1
    assert len(rev_store.list_manual_outreach_logs(cand_id)) == 1

    # 4. Draft revision and in-place sent immutability handling:
    # A sent draft cannot be edited in place (must maintain audit trail)
    edit_resp = client.post(
        f"/sales/drafts/{draft_id}/edit",
        data={
            "revision": 1,
            "subject": "Proposta Aggiornata Revisione 2",
            "body": "Testo modificato per revisione 2.",
            "reviewer": "operator_editor",
            "note": "Aggiornato oggetto",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert edit_resp.status_code == 303
    # Edit of sent draft is rejected to protect sent audit state
    assert "error=" in edit_resp.headers["location"]
    assert "cannot%20edit%20a%20sent" in edit_resp.headers["location"].lower()
    rev1_draft = rev_store.get_draft(draft_id)
    assert rev1_draft.revision == 1
    assert rev1_draft.send_status == "sent"


def test_03_suppression_dnc_and_client_handoff_safety(client, csrf_setup):
    """Verify suppression/DNC enforcement and web client deep link generation."""
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    rev_store: ReviewStore = svcs["rev_store"]
    supp_store: SuppressionStore = svcs["suppression_svc"]

    supp_domain = "suppressed-company.it"
    cand_id = f"cand:domain:{supp_domain}"

    cand = CandidateCompany(
        candidate_id=cand_id,
        canonical_domain=supp_domain,
        company_name="Suppressed Company",
        qualification_outcome="qualified_for_enrichment",
        discovery_status="qualified",
        cold_outreach_allowed=True,
    )
    cand_store.save_candidate(cand)

    supp_email = f"info@{supp_domain}"
    supp_store.add_suppression(email=supp_email, company_domain=supp_domain, reason="opt_out", source="manual_test")

    contact = ContactCandidate(
        contact_id="cnt:supp:user",
        candidate_id=cand_id,
        work_email=supp_email,
        email_status="verified",
    )
    cand_store.save_contact(contact, candidate_id=cand_id)

    draft_id = "draft:manual:suppressed_001"
    draft_dict = {
        "draft_id": draft_id,
        "lead_id": cand_id,
        "contact_id": contact.contact_id,
        "recipient_name": "Suppressed User",
        "recipient_email": supp_email,
        "subject": "Unsolicited message",
        "body": "Hello world",
        "approval_status": "approved",
        "send_status": "not_sent",
    }
    draft = StoredDraft(**draft_dict, content_hash=compute_content_fingerprint(draft_dict))
    rev_store.save_draft(draft)

    # 1. New outreach dispatch to suppressed contact must be BLOCKED
    supp_attempt = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "BLOCKED-01",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert supp_attempt.status_code == 303
    assert "suppressed" in supp_attempt.headers["location"].lower()
    # Ensure no log created
    assert len(rev_store.list_manual_outreach_logs(cand_id)) == 0

    # 2. Retrospective audit log is allowed for compliance history tracking
    retro_attempt = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "is_retrospective_audit": "1",
            "external_ref": "RETRO-AUDIT-01",
            "operator_notes": "Logging past historical event prior to DNC status.",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert retro_attempt.status_code == 303
    assert "retrospective" in retro_attempt.headers["location"].lower() or "audit" in retro_attempt.headers["location"].lower()
    assert len(rev_store.list_manual_outreach_logs(cand_id)) == 1

    # 3. Client Handoff Safety: URL Encoding and Long-Body Protection
    long_body = "Line of proposal.\n" * 120  # ~2160 chars, exceeds safe GET URL threshold (>1500 chars)
    long_draft_id = "draft:manual:long_body_001"
    long_dict = {
        "draft_id": long_draft_id,
        "lead_id": cand_id,
        "contact_id": "cnt:safe:user",
        "recipient_name": "Safe Contact",
        "recipient_email": "safe.test@company.it",
        "subject": "Important BIM Notice & Proposal: Project 2026",
        "body": long_body,
        "approval_status": "approved",
        "send_status": "not_sent",
    }
    long_draft = StoredDraft(**long_dict, content_hash=compute_content_fingerprint(long_dict))
    rev_store.save_draft(long_draft)

    resp_long = client.get(f"/sales/drafts/{long_draft_id}")
    assert resp_long.status_code == 200
    # Recipient and subject must be URL encoded in deep links
    assert "to=safe.test%40company.it" in resp_long.text or "to=safe.test@company.it" in resp_long.text
    assert "Important+BIM+Notice" in resp_long.text or "Important%20BIM%20Notice" in resp_long.text
    # When body > 1500 chars, template omits &body= from URL to avoid browser truncation / query exposure
    assert "title=\"Draft body is long. Click 'Copy Email Body' and paste directly into Gmail.\"" in resp_long.text
    assert "Copy Email Body" in resp_long.text


def test_04_candidate_manual_draft_external_schedule_watchlist_and_send_lifecycle(
    client, csrf_setup, isolated_manual_dispatch_db_env, monkeypatch
):
    """
    Sections 7, 8 & 9 regression test:
    - Verifies Candidate/ReviewStore create-manual-draft -> draft detail Copy controls -> approve -> log-manual-send
      end-to-end with zero outbound_jobs queue admission and zero MailboxDraftRecord coupling.
    - Verifies Watchlist behavior for externally scheduled-but-unsent emails:
      1. Watchlist blocks secondary cold-outreach draft creation while held.
      2. Exposes real workflow conflict: log-manual-send rejects a watchlisted candidate unless
         re-qualified via review?decision=approve first (and review leaves stale watchlist table row active).
      3. Cancelling a simulated external schedule via review?decision=approve restores eligibility
         without creating any false 'sent' draft or fabricated historical outreach record.
      4. Confirming actual external send after release atomically records manual_outreach_log,
         historical_outreach_events, contacted lock, and permanent duplicate cold-outreach block.
    """
    from sales_engine.inbox.mailbox_repository import MailboxRepository
    from sales_engine.sending.outbound_queue_store import OutboundQueueStore

    monkeypatch.setenv("SMTP_FROM_EMAIL", "info@pybim.com")
    monkeypatch.setenv("SMTP_ALLOWED_SENDERS", "info@pybim.com,info@pybim.it")

    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    rev_store: ReviewStore = svcs["rev_store"]
    db_path = isolated_manual_dispatch_db_env

    cid = "cand:domain:extsched-studio.it"
    recip_email = "elena@extsched-studio.it"

    cand = CandidateCompany(
        candidate_id=cid,
        canonical_domain="extsched-studio.it",
        company_name="ExtSched Architettura SRL",
        discovery_source="acceptance_test",
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="finalized",
        manual_review_decision="APPROVED",
        cold_outreach_allowed=True,
        historical_contact_status="uncontacted",
        previous_outreach_detected=False,
    )
    cand_store.save_candidate(cand)

    contact = ContactCandidate(
        contact_id="cnt:elena:extsched",
        candidate_id=cid,
        full_name="Elena Verde",
        work_email=recip_email,
        job_title="Partner",
        email_status="verified",
        email_confidence=95,
    )
    cand_store.save_contact(contact, candidate_id=cid)

    # A. Create manual candidate draft via ReviewStore endpoint (no LLM, no SMTP, no MailboxDraftRecord)
    create_resp = client.post(
        f"/sales/candidates/{cid}/create-manual-draft",
        data={
            "contact_id": contact.contact_id,
            "recipient_email": recip_email,
            "recipient_name": "Elena Verde",
            "sender_email": "info@pybim.it",
            "subject": "pyBIM Collaboration — ExtSched Architettura",
            "body": "Gentile Elena,\nVorremmo presentarvi i nostri workflow OpenBIM.",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert create_resp.status_code == 303
    loc = create_resp.headers["location"]
    assert loc.startswith("/sales/drafts/draft:manual:")
    draft_id = loc.split("/sales/drafts/")[1].split("?")[0]

    staged = rev_store.get_draft(draft_id)
    assert staged is not None
    assert staged.sender_email == "info@pybim.it"
    assert staged.recipient_email == recip_email
    assert staged.approval_status == "pending_review"
    assert staged.send_status == "not_sent"

    # Disconnected MailboxRepository must contain zero drafts; queue must contain zero outbound jobs
    assert MailboxRepository(db_path=db_path, auto_migrate=True).count_drafts() == 0
    assert OutboundQueueStore(db_path=db_path, auto_apply_schema=False).count_jobs() == 0

    # Approve draft and verify manual Copy controls render while staying unsent
    app_resp = client.post(
        f"/sales/drafts/{draft_id}/approve",
        data={"revision": staged.revision, "reviewer": "qa_operator", "csrf_token": csrf_token},
        headers=headers,
        follow_redirects=False,
    )
    assert app_resp.status_code == 303
    detail_resp = client.get(f"/sales/drafts/{draft_id}")
    assert detail_resp.status_code == 200
    assert "Copy Subject" in detail_resp.text
    assert "Copy Email Body" in detail_resp.text
    assert rev_store.get_draft(draft_id).send_status == "not_sent"
    assert rev_store.list_manual_outreach_logs(cid) == []
    assert cand_store.get_historical_outreach_for_candidate(cid) == []

    # B. Place candidate on Watchlist to simulate holding during external Register.it scheduling
    watch_resp = client.post(
        f"/sales/candidates/{cid}/watch",
        data={
            "reason": "Scheduled externally in Register.it Webmail for 2026-12-01 09:00",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert watch_resp.status_code == 303
    held_cand = cand_store.get_candidate(cid)
    assert held_cand.discovery_status == "watchlist"
    assert is_candidate_outreach_eligible(held_cand) is False

    # Secondary cold draft creation is blocked while watchlisted
    dup_draft_resp = client.post(
        f"/sales/candidates/{cid}/create-manual-draft",
        data={
            "contact_id": contact.contact_id,
            "recipient_email": recip_email,
            "sender_email": "info@pybim.it",
            "subject": "Duplicate Draft While Held",
            "body": "Should be blocked",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert dup_draft_resp.status_code == 303
    assert "not%20eligible" in dup_draft_resp.headers["location"].lower() or "error=" in dup_draft_resp.headers["location"].lower()
    _, total_drafts = rev_store.list_drafts()
    assert total_drafts == 1

    # Confirm actual Watchlist conflict: non-retrospective log-manual-send is blocked while watchlisted
    blocked_log_resp = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "REG-IT-WHILE-WATCHED",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert blocked_log_resp.status_code == 303
    assert "not%20eligible" in blocked_log_resp.headers["location"].lower()
    assert rev_store.get_draft(draft_id).send_status == "not_sent"
    assert rev_store.list_manual_outreach_logs(cid) == []
    assert cand_store.get_historical_outreach_for_candidate(cid) == []

    # C. Cancel simulated external schedule cleanly without creating any false sent record:
    # review(decision='approve') restores discovery_status='qualified' while draft stays not_sent
    restore_resp = client.post(
        f"/sales/candidates/{cid}/review",
        data={
            "decision": "approve",
            "notes": "External Register.it schedule cancelled/released prior to send",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert restore_resp.status_code == 303
    restored = cand_store.get_candidate(cid)
    assert restored.discovery_status == "qualified"
    assert is_candidate_outreach_eligible(restored) is True
    assert rev_store.get_draft(draft_id).send_status == "not_sent"
    assert rev_store.list_manual_outreach_logs(cid) == []
    assert cand_store.get_historical_outreach_for_candidate(cid) == []

    # D. Re-hold -> release -> confirm actual external send in Register.it Webmail
    assert client.post(
        f"/sales/candidates/{cid}/watch",
        data={"reason": "Rescheduled externally in Register.it", "csrf_token": csrf_token},
        headers=headers,
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        f"/sales/candidates/{cid}/review",
        data={"decision": "approve", "notes": "External send confirmed; releasing hold to log send", "csrf_token": csrf_token},
        headers=headers,
        follow_redirects=False,
    ).status_code == 303

    confirm_resp = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "REG-IT-SENT-2026-11-30",
            "operator_notes": "Sent manually via Register.it Webmail from info@pybim.it",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert confirm_resp.status_code == 303
    assert "confirmed" in confirm_resp.headers["location"].lower()

    # Verify durable state across stores, zero queue admission, and permanent cold-outreach lock
    assert rev_store.get_draft(draft_id).send_status == "sent"
    assert len(rev_store.list_manual_outreach_logs(cid)) == 1
    assert len(cand_store.get_historical_outreach_for_candidate(cid)) == 1
    final_cand = cand_store.get_candidate(cid)
    assert final_cand.historical_contact_status == "contacted"
    assert final_cand.previous_outreach_detected is True
    assert final_cand.cold_outreach_allowed is False
    assert is_candidate_outreach_eligible(final_cand) is False
    assert OutboundQueueStore(db_path=db_path, auto_apply_schema=False).count_jobs() == 0

    # Prior outreach permanently blocks new cold manual drafts
    post_send_draft = client.post(
        f"/sales/candidates/{cid}/create-manual-draft",
        data={
            "contact_id": contact.contact_id,
            "recipient_email": recip_email,
            "sender_email": "info@pybim.it",
            "subject": "Second Cold Attempt",
            "body": "Must be rejected",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert post_send_draft.status_code == 303
    assert "prior%20outreach%20history" in post_send_draft.headers["location"].lower()


def _seed_ready_candidate_and_draft(db_path: str, slug: str, recipient_email: str):
    """Helper to seed an approved candidate, verified contact, finalized register record, and approved unsent draft."""
    from sales_engine.leads.register_models import LeadRegisterRecord
    from sales_engine.leads.register_store import LeadRegisterStore

    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    rev_store = svcs["rev_store"]
    reg_store = LeadRegisterStore(db_path=db_path)

    cid = f"cand:domain:{slug}.example"
    dom = f"{slug}.example"
    cand = CandidateCompany(
        candidate_id=cid,
        canonical_domain=dom,
        company_name=f"Fault Studio {slug}",
        discovery_source="fault_injection_test",
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="finalized",
        manual_review_decision="APPROVED",
        cold_outreach_allowed=True,
        historical_contact_status="uncontacted",
        previous_outreach_detected=False,
    )
    cand_store.save_candidate(cand)

    contact = ContactCandidate(
        contact_id=f"cnt:{slug}:01",
        candidate_id=cid,
        full_name="Marco Rossi",
        work_email=recipient_email,
        job_title="BIM Director",
        email_status="verified",
        email_confidence=95,
    )
    cand_store.save_contact(contact, candidate_id=cid)

    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            company_name=cand.company_name,
            official_website=f"https://{dom}",
            contact_email_addresses=recipient_email,
            verification_status="OPERATOR_REVIEWED",
        )
    )

    draft_id = f"draft:manual:{slug}_001"
    draft_dict = {
        "draft_id": draft_id,
        "revision": 1,
        "lead_id": cid,
        "contact_id": contact.contact_id,
        "recipient_name": "Marco Rossi",
        "recipient_title": "BIM Director",
        "recipient_email": recipient_email,
        "sender_name": "pyBIM Team",
        "sender_email": "info@pybim.it",
        "subject": f"BIM Collaboration - {slug}",
        "body": "Gentile Marco, ecco una proposta manuale di collaborazione.",
        "service_used": "manual_staged",
        "approval_status": "approved",
        "send_status": "not_sent",
    }
    rev_store.save_draft(StoredDraft(**draft_dict, content_hash=compute_content_fingerprint(draft_dict)))
    return cid, contact, draft_id


def test_09_fault_a_manual_send_failure_before_historical_outreach_prevents_split_state_and_duplicate_cold_outreach(
    isolated_manual_dispatch_db_env, client, csrf_setup, monkeypatch
):
    """
    Fault A (Draft Manual Send):
    Inject SQLite I/O failure immediately BEFORE record_historical_outreach after durable
    manual_outreach_log confirmation commits.
    Verify before AND after restart/retry recovery:
      - Fault reached; truthful repair-required error returned (no false success or leaked internals).
      - Active manual_outreach_log blocks new cold outreach (readiness, create-manual-draft, approve) BEFORE repair.
      - Retrying exact confirmation converges ALL stores atomically with zero duplicate records.
    """
    import sqlite3
    from unittest.mock import patch
    from sales_engine.candidates.candidate_store import CandidateStore
    from sales_engine.leads.register_store import LeadRegisterStore
    from sales_engine.sending.outbound_queue_store import OutboundQueueStore
    from backend.sales_ui.router import evaluate_candidate_readiness

    db_path = isolated_manual_dispatch_db_env
    recip_email = "marco@fault-a-draft.example"
    cid, contact, draft_id = _seed_ready_candidate_and_draft(db_path, "fault-a-draft", recip_email)
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    fault_hits = {"count": 0}

    def _fail_record_historical_outreach(*args, **kwargs):
        fault_hits["count"] += 1
        raise sqlite3.OperationalError("simulated I/O failure before record_historical_outreach")

    monkeypatch.setenv("SMTP_ALLOWED_SENDERS", "info@pybim.it")
    with monkeypatch.context() as mp, patch("smtplib.SMTP") as mock_smtp:
        mp.setattr(CandidateStore, "record_historical_outreach", _fail_record_historical_outreach)
        first_resp = client.post(
            f"/sales/drafts/{draft_id}/log-manual-send",
            data={
                "channel": "email",
                "confirm_external_transmission": "1",
                "external_ref": "REG-IT-FAULT-A-001",
                "operator_notes": "Sent manually via Register.it before crash",
                "csrf_token": csrf_token,
            },
            headers=headers,
            follow_redirects=False,
        )
        assert fault_hits["count"] == 1
        assert first_resp.status_code == 303
        first_loc = urllib.parse.unquote(first_resp.headers.get("location", ""))
        assert "error=" in first_loc.lower()
        assert "requires repair" in first_loc.lower()
        assert "confirmed and logged" not in first_loc.lower()
        assert "sqlite" not in first_loc.lower()
        mock_smtp.assert_not_called()

    # Verify durable state & fail-closed duplicate cold-outreach protection BEFORE retry recovery
    pre_rev = ReviewStore(db_path=db_path)
    pre_cand_store = CandidateStore(db_path=db_path)
    pre_reg_store = LeadRegisterStore(db_path=db_path)
    svcs = get_console_services()
    pre_logs = [m for m in pre_rev.list_manual_outreach_logs(cid) if not m.get("is_voided")]
    assert len(pre_logs) == 1
    orig_log_id = pre_logs[0]["log_id"]
    orig_logged_at = pre_logs[0]["logged_at"]
    assert pre_cand_store.get_historical_outreach_for_candidate(cid) == []
    assert pre_rev.get_draft(draft_id).send_status == "not_sent"

    pre_cand = pre_cand_store.get_candidate(cid)
    assert is_candidate_outreach_eligible(pre_cand, rev_store=pre_rev, cand_store=pre_cand_store) is False
    pre_readiness = evaluate_candidate_readiness(
        pre_cand,
        cand_store=pre_cand_store,
        suppression_svc=svcs["suppression_svc"],
        reg_store=pre_reg_store,
        rev_store=pre_rev,
    )
    assert pre_readiness["is_previously_contacted"] is True
    assert pre_readiness["can_generate_draft"] is False

    # Secondary cold draft creation & re-approval MUST fail closed BEFORE retry repair
    blocked_create = client.post(
        f"/sales/candidates/{cid}/create-manual-draft",
        data={
            "contact_id": contact.contact_id,
            "recipient_email": recip_email,
            "sender_email": "info@pybim.it",
            "subject": "Second Cold Attempt Before Repair",
            "body": "Must be blocked due to active manual_outreach_log",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert blocked_create.status_code == 303
    assert "error=" in blocked_create.headers.get("location", "").lower()

    # Exact retry with fresh stores repairs downstream state idempotently
    retry_resp = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "REG-IT-FAULT-A-001",
            "operator_notes": "Sent manually via Register.it before crash",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert retry_resp.status_code == 303
    assert "message=" in retry_resp.headers.get("location", "").lower()

    fresh_rev = ReviewStore(db_path=db_path)
    fresh_cand_store = CandidateStore(db_path=db_path)
    fresh_reg_store = LeadRegisterStore(db_path=db_path)

    logs = [m for m in fresh_rev.list_manual_outreach_logs(cid) if not m.get("is_voided")]
    assert len(logs) == 1
    assert logs[0]["log_id"] == orig_log_id
    assert logs[0]["logged_at"] == orig_logged_at
    hist_events = fresh_cand_store.get_historical_outreach_for_candidate(cid)
    assert len(hist_events) == 1
    assert hist_events[0]["raw_row_hash"] == orig_log_id

    reloaded_cand = fresh_cand_store.get_candidate(cid)
    reloaded_draft = fresh_rev.get_draft(draft_id)
    readiness = evaluate_candidate_readiness(
        reloaded_cand,
        cand_store=fresh_cand_store,
        suppression_svc=svcs["suppression_svc"],
        reg_store=fresh_reg_store,
        rev_store=fresh_rev,
    )
    assert reloaded_cand.historical_contact_status == "contacted"
    assert reloaded_cand.previous_outreach_detected is True
    assert reloaded_cand.cold_outreach_allowed is False
    assert is_candidate_outreach_eligible(reloaded_cand, rev_store=fresh_rev, cand_store=fresh_cand_store) is False
    assert readiness["is_previously_contacted"] is True
    assert readiness["can_generate_draft"] is False
    assert reloaded_draft.send_status == "sent"
    assert OutboundQueueStore(db_path=db_path, auto_apply_schema=False).count_jobs() == 0


def test_10_fault_b_manual_send_failure_before_save_candidate_repairs_on_retry(
    isolated_manual_dispatch_db_env, client, csrf_setup, monkeypatch
):
    """
    Fault B (Draft Manual Send):
    Inject SQLite I/O failure immediately BEFORE mark_candidate_contacted (after record_historical_outreach
    ran inside the atomic downstream BEGIN IMMEDIATE transaction).
    Verify atomic downstream rollback, truthful repair message, cold-outreach block, and retry recovery.
    """
    import sqlite3
    from sales_engine.candidates.candidate_store import CandidateStore

    db_path = isolated_manual_dispatch_db_env
    recip_email = "marco@fault-b-draft.example"
    cid, contact, draft_id = _seed_ready_candidate_and_draft(db_path, "fault-b-draft", recip_email)
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    fault_hits = {"count": 0}

    def _fail_mark_candidate_contacted(*args, **kwargs):
        fault_hits["count"] += 1
        raise sqlite3.OperationalError("simulated I/O failure before mark_candidate_contacted")

    with monkeypatch.context() as mp:
        mp.setattr(CandidateStore, "mark_candidate_contacted", _fail_mark_candidate_contacted)
        first_resp = client.post(
            f"/sales/drafts/{draft_id}/log-manual-send",
            data={
                "channel": "email",
                "confirm_external_transmission": "1",
                "external_ref": "REG-IT-FAULT-B-001",
                "csrf_token": csrf_token,
            },
            headers=headers,
            follow_redirects=False,
        )
        assert fault_hits["count"] == 1
        assert first_resp.status_code == 303
        assert "error=" in first_resp.headers.get("location", "").lower()

    # Before retry: downstream BEGIN IMMEDIATE rolled back cleanly; manual_outreach_log preserved
    pre_rev = ReviewStore(db_path=db_path)
    pre_cand_store = CandidateStore(db_path=db_path)
    assert len(pre_rev.list_manual_outreach_logs(cid)) == 1
    assert pre_cand_store.get_historical_outreach_for_candidate(cid) == []
    assert pre_cand_store.get_candidate(cid).historical_contact_status == "uncontacted"

    retry_resp = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "REG-IT-FAULT-B-001",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert retry_resp.status_code == 303
    assert "message=" in retry_resp.headers.get("location", "").lower()

    fresh_rev = ReviewStore(db_path=db_path)
    fresh_cand_store = CandidateStore(db_path=db_path)
    reloaded_cand = fresh_cand_store.get_candidate(cid)
    reloaded_draft = fresh_rev.get_draft(draft_id)

    assert len(fresh_rev.list_manual_outreach_logs(cid)) == 1
    assert len(fresh_cand_store.get_historical_outreach_for_candidate(cid)) == 1
    assert reloaded_cand.historical_contact_status == "contacted"
    assert reloaded_cand.cold_outreach_allowed is False
    assert reloaded_draft.send_status == "sent"


def test_11_fault_c_manual_send_failure_before_save_draft_updates_sent_status_safely(
    isolated_manual_dispatch_db_env, client, csrf_setup, monkeypatch
):
    """
    Fault C (Draft Manual Send):
    Inject SQLite I/O failure immediately BEFORE update_draft_status marks send_status='sent'
    inside the atomic downstream transaction.
    Verify error is NOT swallowed as success, draft is hidden from /sales/approved before & after retry,
    and retry converges all 4 stores cleanly.
    """
    import sqlite3
    from sales_engine.candidates.candidate_store import CandidateStore

    db_path = isolated_manual_dispatch_db_env
    recip_email = "marco@fault-c-draft.example"
    cid, contact, draft_id = _seed_ready_candidate_and_draft(db_path, "fault-c-draft", recip_email)
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    fault_hits = {"count": 0}

    def _fail_update_draft_status(*args, **kwargs):
        fault_hits["count"] += 1
        raise sqlite3.OperationalError("simulated I/O failure before update_draft_status")

    with monkeypatch.context() as mp:
        mp.setattr(ReviewStore, "update_draft_status", _fail_update_draft_status)
        first_resp = client.post(
            f"/sales/drafts/{draft_id}/log-manual-send",
            data={
                "channel": "email",
                "confirm_external_transmission": "1",
                "external_ref": "REG-IT-FAULT-C-001",
                "csrf_token": csrf_token,
            },
            headers=headers,
            follow_redirects=False,
        )
        assert fault_hits["count"] == 1
        assert first_resp.status_code == 303
        loc = first_resp.headers.get("location", "").lower()
        assert "error=" in loc
        assert "confirmed%20and%20logged" not in loc

    # Even BEFORE retry repair, confirmed manually-sent draft must not be offered in /sales/approved
    pre_approved = client.get("/sales/approved")
    assert pre_approved.status_code == 200
    assert draft_id not in pre_approved.text

    retry_resp = client.post(
        f"/sales/drafts/{draft_id}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "REG-IT-FAULT-C-001",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert retry_resp.status_code == 303
    assert "message=" in retry_resp.headers.get("location", "").lower()

    fresh_rev = ReviewStore(db_path=db_path)
    fresh_cand_store = CandidateStore(db_path=db_path)
    reloaded_draft = fresh_rev.get_draft(draft_id)
    approved_resp = client.get("/sales/approved")
    assert approved_resp.status_code == 200

    assert len(fresh_rev.list_manual_outreach_logs(cid)) == 1
    assert len(fresh_cand_store.get_historical_outreach_for_candidate(cid)) == 1
    assert fresh_cand_store.get_candidate(cid).cold_outreach_allowed is False
    assert reloaded_draft.send_status == "sent"
    assert draft_id not in approved_resp.text


def test_12_concurrent_log_manual_send_and_identity_conflict_protection(
    isolated_manual_dispatch_db_env, client, csrf_setup, monkeypatch
):
    """
    Covers 16A/B/C/D/E:
    - 16E: Initial tx1 failure before manual_outreach_log writes reports error without fabricating sent state; retry succeeds.
    - 16B: Concurrent matching confirmations with Barrier(2) serialize safely without duplicates or IntegrityError.
    - 16A: Exact synced retry preserves identical single log & historical record.
    - 16C: Conflicting draft_id / external_ref identity rejected cleanly without overwriting.
    - 16D: Pre-seeded incomplete active manual_outreach_log blocks new cold draft & approve before repair, then repairs cleanly.
    """
    import sqlite3
    import threading
    from sales_engine.candidates.candidate_store import CandidateStore

    db_path = isolated_manual_dispatch_db_env
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    monkeypatch.setenv("SMTP_ALLOWED_SENDERS", "info@pybim.it")

    # 16E: Initial tx1 persistence failure leaves zero false records; subsequent retry succeeds
    cid_e, _, draft_e = _seed_ready_candidate_and_draft(db_path, "initial-fail-e", "elena@fail-e.example")

    def _fail_tx1(*args, **kwargs):
        raise sqlite3.OperationalError("simulated tx1 storage failure")

    with monkeypatch.context() as mp:
        mp.setattr(ReviewStore, "log_manual_outreach", _fail_tx1)
        resp_fail_e = client.post(
            f"/sales/drafts/{draft_e}/log-manual-send",
            data={
                "channel": "email",
                "confirm_external_transmission": "1",
                "external_ref": "EXT-INIT-FAIL-01",
                "csrf_token": csrf_token,
            },
            headers=headers,
            follow_redirects=False,
        )
        assert resp_fail_e.status_code == 303
        assert "error=" in resp_fail_e.headers.get("location", "").lower()

    rev_store = ReviewStore(db_path=db_path)
    assert rev_store.list_manual_outreach_logs(cid_e) == []
    assert rev_store.get_draft(draft_e).send_status == "not_sent"

    resp_ok_e = client.post(
        f"/sales/drafts/{draft_e}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "EXT-INIT-FAIL-01",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resp_ok_e.status_code == 303
    assert "confirmed" in resp_ok_e.headers.get("location", "").lower()
    assert rev_store.get_draft(draft_e).send_status == "sent"

    # 16A: Synchronized exact retry stays idempotent
    resp_dup_e = client.post(
        f"/sales/drafts/{draft_e}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "EXT-INIT-FAIL-01",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resp_dup_e.status_code == 303
    assert "duplicate" in resp_dup_e.headers.get("location", "").lower()
    assert len(rev_store.list_manual_outreach_logs(cid_e)) == 1
    assert len(CandidateStore(db_path=db_path).get_historical_outreach_for_candidate(cid_e)) == 1

    # 16C: Conflicting identity / external_ref rejected cleanly without merging
    cid_other, _, draft_other = _seed_ready_candidate_and_draft(db_path, "other-cand-c", "other@other-c.example")
    conflict_ext = client.post(
        f"/sales/drafts/{draft_other}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "EXT-INIT-FAIL-01",  # Belongs to cid_e / draft_e!
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert conflict_ext.status_code == 303
    assert "error=" in conflict_ext.headers.get("location", "").lower()
    assert rev_store.list_manual_outreach_logs(cid_other) == []

    # 16B: Concurrent duplicate confirmation calls via Barrier(2) and separate ReviewStore connections
    cid_b, _, draft_b = _seed_ready_candidate_and_draft(db_path, "concurrent-b", "team@conc-b.example")
    barrier = threading.Barrier(2)
    results = []

    def _worker():
        store = ReviewStore(db_path=db_path)
        barrier.wait()
        res = store.log_manual_outreach(
            candidate_id=cid_b,
            recipient_email="team@conc-b.example",
            subject=f"BIM Collaboration - concurrent-b",
            draft_id=draft_b,
            revision=1,
            external_ref="CONC-EXT-B-01",
        )
        results.append(res)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert len(results) == 2
    assert sum(1 for r in results if not r["duplicate"] and not r["conflict"]) == 1
    assert sum(1 for r in results if r["duplicate"] and not r["conflict"]) == 1
    assert len(rev_store.list_manual_outreach_logs(cid_b)) == 1

    # 16D: Pre-seeded incomplete active confirmation blocks new cold draft & approve BEFORE repair, then recovers
    cid_d, contact_d, draft_d = _seed_ready_candidate_and_draft(db_path, "preseed-partial-d", "lead@partial-d.example")
    pre_res = rev_store.log_manual_outreach(
        candidate_id=cid_d,
        recipient_email="lead@partial-d.example",
        subject=f"BIM Collaboration - preseed-partial-d",
        draft_id=draft_d,
        revision=1,
        external_ref="PARTIAL-D-01",
    )
    assert pre_res["duplicate"] is False
    # Candidate is still uncontacted & draft is still not_sent
    assert CandidateStore(db_path=db_path).get_candidate(cid_d).cold_outreach_allowed is True
    assert rev_store.get_draft(draft_d).send_status == "not_sent"

    blocked_d = client.post(
        f"/sales/candidates/{cid_d}/create-manual-draft",
        data={
            "contact_id": contact_d.contact_id,
            "recipient_email": "lead@partial-d.example",
            "sender_email": "info@pybim.it",
            "subject": "Must Be Blocked Before Repair",
            "body": "Blocked",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert blocked_d.status_code == 303
    assert "error=" in blocked_d.headers.get("location", "").lower()

    approve_blocked_d = client.post(
        f"/sales/drafts/{draft_d}/approve",
        data={"revision": 1, "reviewer": "qa_op", "csrf_token": csrf_token},
        headers=headers,
        follow_redirects=False,
    )
    assert approve_blocked_d.status_code == 303
    assert "error=" in approve_blocked_d.headers.get("location", "").lower()

    repair_d = client.post(
        f"/sales/drafts/{draft_d}/log-manual-send",
        data={
            "channel": "email",
            "confirm_external_transmission": "1",
            "external_ref": "PARTIAL-D-01",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert repair_d.status_code == 303
    assert "repaired" in repair_d.headers.get("location", "").lower()
    assert rev_store.get_draft(draft_d).send_status == "sent"
    assert len(CandidateStore(db_path=db_path).get_historical_outreach_for_candidate(cid_d)) == 1
    assert CandidateStore(db_path=db_path).get_candidate(cid_d).cold_outreach_allowed is False

    # 16G: Unrelated valid candidate remains cleanly draftable
    cid_u, contact_u, _ = _seed_ready_candidate_and_draft(db_path, "unrelated-ok-g", "clean@unrelated-g.example")
    ok_u = client.post(
        f"/sales/candidates/{cid_u}/create-manual-draft",
        data={
            "contact_id": contact_u.contact_id,
            "recipient_email": "clean@unrelated-g.example",
            "sender_email": "info@pybim.it",
            "subject": "Valid Unrelated Manual Draft",
            "body": "Hello team, valid draft.",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert ok_u.status_code == 303
    assert "/sales/drafts/draft:manual:" in ok_u.headers.get("location", "")
