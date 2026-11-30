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
