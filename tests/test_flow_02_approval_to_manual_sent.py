"""
tests/test_flow_02_approval_to_manual_sent.py

Acceptance tests for FLOW-02: Simplified Approval-to-Manual-Sent Workflow.
Strictly verifies:
1. Operator Suitability Approval without research finalization cannot place a candidate into Ready to Email.
2. Finalized Research + Operator Approval + Verified Recipient promotes to Ready to Email without requiring a draft.
3. Historical Contact and DNC/Suppression prevent entering Ready to Email.
4. Operator Manual Send via Thunderbird:
   - Validates authorized pyBIM sender accounts.
   - Requires explicit confirmation checkbox.
   - Records Europe/Rome timestamp, Thunderbird client tag, and audit metadata.
   - Transitions candidate atomically to Sent Manually and Previously Contacted.
   - Enforces idempotency / double-click protection.
5. Audited Void Correction:
   - Requires operator rationale.
   - Marks record as voided without deleting history.
   - Restores candidate cold outreach eligibility when no other active outreach exists.
6. Register.it IMAP compatibility fields exist in database schema.
"""

import os
import uuid
import urllib.parse
import pytest
from starlette.testclient import TestClient

from backend.main import app
from backend.schemas import ContactCandidate
from backend.sales_ui.router import (
    get_console_services,
    evaluate_candidate_readiness,
    AUTHORIZED_MANUAL_SENDER_ACCOUNTS,
    get_europe_rome_now,
)
from sales_engine.candidates.models import CandidateCompany
from sales_engine.leads.register_models import LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.sending.review_store import ReviewStore


from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture(autouse=True)
def isolated_flow02_db_env(tmp_path, monkeypatch):
    """Preliminary offline isolation: bind every test to a disposable tmp_path SQLite DB and disable live sending."""
    test_db = str(tmp_path / "flow02_isolated.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", test_db)
    monkeypatch.setenv("SALESAI_DB_PATH", test_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", test_db)
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    return test_db


@pytest.fixture
def auth_session(isolated_flow02_db_env):
    with open_authenticated_test_client(
        isolated_flow02_db_env,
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


def test_01_unresearched_candidate_approved_suitability_cannot_become_ready_to_email(client, csrf_setup):
    """
    1. Unresearched Candidate:
       An operator approving suitability on an unresearched candidate must NOT place them
       into Ready to Email ('draft_ready'). The candidate requires research finalization first.
    """
    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    reg_store = LeadRegisterStore(db_path=cand_store.db_path)

    cid = f"cand:domain:flow02-unresearched-{uuid.uuid4().hex[:6]}.com"
    dom = f"flow02-unresearched-{uuid.uuid4().hex[:6]}.com"

    cand = CandidateCompany(
        candidate_id=cid,
        canonical_domain=dom,
        company_name="Unresearched BIM Studio",
        discovery_source="acceptance_test",
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="unresearched",
        manual_review_decision="APPROVED",  # Operator clicked Approve for Outreach
        cold_outreach_allowed=True,
        historical_contact_status="uncontacted",
        previous_outreach_detected=False,
    )
    cand_store.save_candidate(cand)

    contact = ContactCandidate(
        contact_id=f"cnt:{uuid.uuid4().hex[:6]}",
        candidate_id=cid,
        full_name="Andrea Rossi",
        work_email=f"andrea@{dom}",
        job_title="Director",
        email_status="verified",
        email_confidence=95,
    )
    cand_store.save_contact(contact, candidate_id=cid)

    # Evaluate readiness
    eval_result = evaluate_candidate_readiness(
        cand=cand,
        cand_store=cand_store,
        suppression_svc=svcs["suppression_svc"],
        reg_store=reg_store,
    )

    # Must NOT be draft_ready / Ready to Email
    assert eval_result["effective_readiness"] != "draft_ready"
    assert eval_result["can_generate_draft"] is False
    assert eval_result["effective_readiness"] in ("needs_research", "review_required", "needs_approval")


def test_02_finalized_research_with_explicit_approval_becomes_ready_to_email_without_draft(client, csrf_setup):
    """
    2. Authoritative Ready to Email:
       When research is finalized (OPERATOR_REVIEWED in register) + suitability is APPROVED + verified recipient,
       the candidate becomes Ready to Email (draft_ready) WITHOUT requiring any StoredDraft or SMTP configuration.
    """
    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    reg_store = LeadRegisterStore(db_path=cand_store.db_path)

    cid = f"cand:domain:flow02-ready-{uuid.uuid4().hex[:6]}.com"
    dom = f"flow02-ready-{uuid.uuid4().hex[:6]}.com"
    recip_email = f"director@{dom}"

    cand = CandidateCompany(
        candidate_id=cid,
        canonical_domain=dom,
        company_name="Ready to Email Engineering",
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
        contact_id=f"cnt:{uuid.uuid4().hex[:6]}",
        candidate_id=cid,
        full_name="Elena Ferrari",
        work_email=recip_email,
        job_title="Managing Partner",
        email_status="verified",
        email_confidence=98,
    )
    cand_store.save_contact(contact, candidate_id=cid)

    # Create finalized research record in register
    rec = LeadRegisterRecord(
        candidate_id=cid,
        company_name="Ready to Email Engineering",
        official_website=f"https://{dom}",
        contact_email_addresses=recip_email,
        verification_status="OPERATOR_REVIEWED",
    )
    reg_store.save_record(rec)

    # Evaluate readiness without ANY drafts created
    eval_result = evaluate_candidate_readiness(
        cand=cand,
        cand_store=cand_store,
        suppression_svc=svcs["suppression_svc"],
        reg_store=reg_store,
    )

    assert eval_result["effective_readiness"] == "draft_ready"
    assert eval_result["readiness_label"] == "Ready to Email"
    assert eval_result["can_generate_draft"] is True
    assert eval_result["verified_recipient_email"] == recip_email

    # Check /sales/leads view includes candidate in ready_to_email queue
    leads_resp = client.get("/sales/leads?queue=ready_to_email")
    assert leads_resp.status_code == 200
    assert cid in leads_resp.text
    assert "Ready to Email" in leads_resp.text
    assert "Mark as Sent" in leads_resp.text


def test_03_restrictions_prevent_ready_to_email(client, csrf_setup):
    """
    3. Restrictions:
       Candidate with prior outreach or DNC/Suppression CANNOT enter Ready to Email,
       even with finalized research and approved suitability.
    """
    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    reg_store = LeadRegisterStore(db_path=cand_store.db_path)

    cid = f"cand:domain:flow02-restricted-{uuid.uuid4().hex[:6]}.com"
    dom = f"flow02-restricted-{uuid.uuid4().hex[:6]}.com"
    recip_email = f"info@{dom}"

    cand = CandidateCompany(
        candidate_id=cid,
        canonical_domain=dom,
        company_name="Restricted BIM Spa",
        discovery_source="acceptance_test",
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="finalized",
        manual_review_decision="APPROVED",
        cold_outreach_allowed=False,
        historical_contact_status="contacted",
        previous_outreach_detected=True,  # Restricted by previous outreach
    )
    cand_store.save_candidate(cand)

    contact = ContactCandidate(
        contact_id=f"cnt:{uuid.uuid4().hex[:6]}",
        candidate_id=cid,
        full_name="Giorgio Bianchi",
        work_email=recip_email,
        job_title="CEO",
        email_status="verified",
        email_confidence=90,
    )
    cand_store.save_contact(contact, candidate_id=cid)

    rec = LeadRegisterRecord(
        candidate_id=cid,
        company_name="Restricted BIM Spa",
        official_website=f"https://{dom}",
        contact_email_addresses=recip_email,
        verification_status="OPERATOR_REVIEWED",
    )
    reg_store.save_record(rec)

    eval_result = evaluate_candidate_readiness(
        cand=cand,
        cand_store=cand_store,
        suppression_svc=svcs["suppression_svc"],
        reg_store=reg_store,
    )

    assert eval_result["effective_readiness"] in ("prior_contact", "suppressed", "not_eligible")
    assert eval_result["can_generate_draft"] is False


def test_04_mark_as_sent_thunderbird_execution_and_idempotency(client, csrf_setup):
    """
    4. Thunderbird Manual Mark as Sent:
       - Rejects unauthorized sender account.
       - Rejects missing Thunderbird confirmation checkbox.
       - Records valid manual send with Europe/Rome timestamp.
       - Atomically transitions candidate to contacted and cold_outreach_allowed=False.
       - Protects against duplicate / double-click submission.
    """
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    rev_store: ReviewStore = svcs["rev_store"]

    cid = f"cand:domain:flow02-tb-{uuid.uuid4().hex[:6]}.com"
    dom = f"flow02-tb-{uuid.uuid4().hex[:6]}.com"
    recip_email = f"claudio@{dom}"

    cand = CandidateCompany(
        candidate_id=cid,
        canonical_domain=dom,
        company_name="Thunderbird Tested Architetti",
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
        contact_id=f"cnt:{uuid.uuid4().hex[:6]}",
        candidate_id=cid,
        full_name="Claudio Neri",
        work_email=recip_email,
        job_title="Lead Architect",
        email_status="verified",
        email_confidence=95,
    )
    cand_store.save_contact(contact, candidate_id=cid)

    rome_time = get_europe_rome_now().strftime("%Y-%m-%d %H:%M:%S")

    # 4A. Reject unauthorized sender account
    resp_bad_sender = client.post(
        f"/sales/candidates/{cid}/mark-sent",
        data={
            "sender_account": "unauthorized@external.com",
            "recipient_email": recip_email,
            "sent_at": rome_time,
            "confirm_thunderbird_sent": "1",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resp_bad_sender.status_code == 303
    loc = urllib.parse.unquote(resp_bad_sender.headers["location"])
    assert "error=" in loc
    assert "authorized" in loc.lower() or "invalid sender" in loc.lower()

    # 4B. Reject missing confirmation checkbox
    resp_no_check = client.post(
        f"/sales/candidates/{cid}/mark-sent",
        data={
            "sender_account": "info@pybim.it",
            "recipient_email": recip_email,
            "sent_at": rome_time,
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resp_no_check.status_code == 303
    loc_check = urllib.parse.unquote(resp_no_check.headers["location"])
    assert "error=" in loc_check
    assert "confirmation" in loc_check.lower() or "thunderbird" in loc_check.lower()

    # 4C. Valid operator manual send
    idemp_token = f"test_idemp_{cid}_1"
    resp_valid = client.post(
        f"/sales/candidates/{cid}/mark-sent",
        data={
            "sender_account": "info@pybim.it",
            "recipient_email": recip_email,
            "sent_at": rome_time,
            "subject": "Proposta di Collaborazione BIM",
            "operator_notes": "Sent via Thunderbird by operator; personalized introductory portfolio attached.",
            "confirm_thunderbird_sent": "1",
            "idempotency_token": idemp_token,
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resp_valid.status_code == 303

    # Check ReviewStore record
    logs = rev_store.list_manual_outreach_logs(candidate_id=cid)
    assert len(logs) == 1
    log = logs[0]
    assert log["sender_account"] == "info@pybim.it"
    assert log["recipient_email"] == recip_email
    assert log["sent_at"] == rome_time
    assert log["client_app"] == "thunderbird"
    assert log["source"] in ("manual_thunderbird", "operator_manual_confirmation")
    assert log["is_voided"] == 0
    assert log["verification_status"] in ("operator_confirmed", "manually_confirmed")

    # Check CandidateStore candidate updated
    updated_cand = cand_store.get_candidate(cid)
    assert updated_cand.previous_outreach_detected is True
    assert updated_cand.cold_outreach_allowed is False
    assert updated_cand.historical_contact_status == "contacted"

    # Check historical outreach in cand_store
    hist_outreach = cand_store.get_historical_outreach_for_candidate(cid)
    assert len(hist_outreach) >= 1
    assert any("thunderbird" in h.get("source_ref", "").lower() for h in hist_outreach)

    # 4D. Idempotency test: duplicate submission does NOT create a duplicate log
    resp_dup = client.post(
        f"/sales/candidates/{cid}/mark-sent",
        data={
            "sender_account": "info@pybim.it",
            "recipient_email": recip_email,
            "sent_at": rome_time,
            "subject": "Proposta di Collaborazione BIM",
            "confirm_thunderbird_sent": "1",
            "idempotency_token": idemp_token,
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resp_dup.status_code == 303
    logs_after_dup = rev_store.list_manual_outreach_logs(candidate_id=cid)
    assert len(logs_after_dup) == 1  # Still exactly 1!


def test_05_audited_void_correction(client, csrf_setup):
    """
    5. Audited Void:
       - Rejects empty void reason.
       - Marks log as voided (is_voided=1, verification_status='voided', voided_reason recorded).
       - Never deletes row from database.
       - Restores candidate cold outreach eligibility if no other active outreach exists.
    """
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    rev_store: ReviewStore = svcs["rev_store"]

    cid = f"cand:domain:flow02-void-{uuid.uuid4().hex[:6]}.com"
    dom = f"flow02-void-{uuid.uuid4().hex[:6]}.com"
    recip_email = f"stefano@{dom}"

    cand = CandidateCompany(
        candidate_id=cid,
        canonical_domain=dom,
        company_name="Void Testing Studio",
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

    # Mark as sent
    rome_time = get_europe_rome_now().strftime("%Y-%m-%d %H:%M:%S")
    log = rev_store.log_operator_manual_sent(
        candidate_id=cid,
        sender_account="careers@pybim.com",
        recipient_email=recip_email,
        sent_at=rome_time,
        subject="Studio inquiry",
        operator_notes="Accidental click by operator",
    )
    log_id = log["log_id"]

    cand.previous_outreach_detected = True
    cand.cold_outreach_allowed = False
    cand.historical_contact_status = "contacted"
    cand_store.save_candidate(cand)

    # 5A. Reject empty void reason
    resp_empty_reason = client.post(
        f"/sales/manual-sent/{log_id}/void",
        data={
            "void_reason": "   ",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    # Redirects with error message or rejects
    assert resp_empty_reason.status_code == 303
    assert "error=" in resp_empty_reason.headers["location"]

    # Verify log is NOT voided yet
    raw_log = rev_store.get_manual_outreach_log(log_id)
    assert raw_log["is_voided"] == 0

    # 5B. Valid audited void
    resp_void = client.post(
        f"/sales/manual-sent/{log_id}/void",
        data={
            "void_reason": "Sent to incorrect contact; email was rejected by recipient server.",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resp_void.status_code == 303

    # Verify log is marked voided and audited metadata recorded
    voided_log = rev_store.get_manual_outreach_log(log_id)
    assert voided_log is not None
    assert voided_log["is_voided"] == 1
    assert voided_log["verification_status"] == "voided"
    assert voided_log["voided_reason"] == "Sent to incorrect contact; email was rejected by recipient server."
    assert voided_log["voided_at"] is not None

    # Verify candidate restored
    restored_cand = cand_store.get_candidate(cid)
    assert restored_cand.cold_outreach_allowed is True
    assert restored_cand.previous_outreach_detected is False
    assert restored_cand.historical_contact_status == "uncontacted"


def test_06_register_it_imap_fields_present_in_schema():
    """
    6. Register.it IMAP Compatibility:
       Verify all required IMAP reconciliation columns exist in the manual_outreach_log table.
    """
    svcs = get_console_services()
    rev_store: ReviewStore = svcs["rev_store"]

    with rev_store._get_connection() as conn:
        cur = conn.execute("PRAGMA table_info(manual_outreach_log)")
        cols = {r["name"] for r in cur.fetchall()}

    expected_cols = {
        "sender_account",
        "sent_at",
        "source",
        "verification_status",
        "client_app",
        "is_voided",
        "voided_reason",
        "voided_at",
        "voided_by",
        "imap_reconciliation_status",
        "imap_message_id",
        "imap_uid",
        "imap_folder",
        "imap_uidvalidity",
        "imap_matched_at",
        "conversation_id",
        "actual_subject",
        "actual_body",
    }
    for col in expected_cols:
        assert col in cols, f"Expected column {col} missing from manual_outreach_log schema"


def _seed_flow02_ready_candidate(db_path: str, slug: str, recip_email: str):
    svcs = get_console_services()
    cand_store = svcs["cand_store"]
    reg_store = LeadRegisterStore(db_path=db_path)

    cid = f"cand:domain:{slug}.example"
    dom = f"{slug}.example"
    cand = CandidateCompany(
        candidate_id=cid,
        canonical_domain=dom,
        company_name=f"Flow02 Fault Studio {slug}",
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
        full_name="Elena Ferrari",
        work_email=recip_email,
        job_title="Managing Partner",
        email_status="verified",
        email_confidence=98,
    )
    cand_store.save_contact(contact, candidate_id=cid)

    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            company_name=cand.company_name,
            official_website=f"https://{dom}",
            contact_email_addresses=recip_email,
            verification_status="OPERATOR_REVIEWED",
        )
    )
    return cid, contact


def test_07_fault_a_mark_sent_failure_before_historical_outreach_prevents_duplicate_eligibility(
    isolated_flow02_db_env, client, csrf_setup, monkeypatch
):
    """
    Fault A (FLOW-02 mark-sent):
    Inject SQLite I/O failure immediately BEFORE record_historical_outreach after
    log_operator_manual_sent commits to manual_outreach_log.
    Verify before and after restart/retry recovery:
      - Truthful error returned; active manual_outreach_log blocks fresh cold outreach BEFORE retry.
      - Retrying exact request converges historical outreach and candidate state without duplicate rows.
    """
    import sqlite3
    from sales_engine.candidates.candidate_store import CandidateStore
    from backend.sales_ui.router import is_candidate_outreach_eligible

    db_path = isolated_flow02_db_env
    recip_email = "elena@flow02-fault-a.example"
    cid, contact = _seed_flow02_ready_candidate(db_path, "flow02-fault-a", recip_email)
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    rome_time = "2026-11-30 14:00:00"
    idemp = f"tb-fault-a-{uuid.uuid4().hex[:8]}"
    fault_hits = {"count": 0}

    monkeypatch.setenv("SMTP_ALLOWED_SENDERS", "info@pybim.it")

    def _fail_record_historical_outreach(*args, **kwargs):
        fault_hits["count"] += 1
        raise sqlite3.OperationalError("simulated I/O failure before record_historical_outreach")

    with monkeypatch.context() as mp:
        mp.setattr(CandidateStore, "record_historical_outreach", _fail_record_historical_outreach)
        first_resp = client.post(
            f"/sales/candidates/{cid}/mark-sent",
            data={
                "sender_account": "info@pybim.it",
                "recipient_email": recip_email,
                "sent_at": rome_time,
                "subject": "Manual Sent Fault A",
                "confirm_thunderbird_sent": "1",
                "idempotency_token": idemp,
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
        assert "successfully confirmed" not in first_loc.lower()

    # Before retry: durable manual log present and fresh cold draft already blocked
    pre_rev = ReviewStore(db_path=db_path)
    pre_cand_store = CandidateStore(db_path=db_path)
    pre_reg_store = LeadRegisterStore(db_path=db_path)
    svcs = get_console_services()
    pre_logs = [m for m in pre_rev.list_manual_outreach_logs(cid) if not m.get("is_voided")]
    assert len(pre_logs) == 1
    orig_log_id = pre_logs[0]["log_id"]
    assert pre_cand_store.get_historical_outreach_for_candidate(cid) == []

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

    blocked_draft = client.post(
        f"/sales/candidates/{cid}/create-manual-draft",
        data={
            "contact_id": contact.contact_id,
            "recipient_email": recip_email,
            "sender_email": "info@pybim.it",
            "subject": "Cold Attempt Before FLOW-02 Repair",
            "body": "Must be rejected due to active manual_outreach_log",
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert blocked_draft.status_code == 303
    assert "error=" in blocked_draft.headers.get("location", "").lower()

    retry_resp = client.post(
        f"/sales/candidates/{cid}/mark-sent",
        data={
            "sender_account": "info@pybim.it",
            "recipient_email": recip_email,
            "sent_at": rome_time,
            "subject": "Manual Sent Fault A",
            "confirm_thunderbird_sent": "1",
            "idempotency_token": idemp,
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
    reloaded_cand = fresh_cand_store.get_candidate(cid)
    hist_events = fresh_cand_store.get_historical_outreach_for_candidate(cid)
    readiness = evaluate_candidate_readiness(
        reloaded_cand,
        cand_store=fresh_cand_store,
        suppression_svc=svcs["suppression_svc"],
        reg_store=fresh_reg_store,
        rev_store=fresh_rev,
    )

    assert len(hist_events) == 1
    assert hist_events[0]["raw_row_hash"] == orig_log_id
    assert reloaded_cand.historical_contact_status == "contacted"
    assert reloaded_cand.previous_outreach_detected is True
    assert reloaded_cand.cold_outreach_allowed is False
    assert is_candidate_outreach_eligible(reloaded_cand, rev_store=fresh_rev, cand_store=fresh_cand_store) is False
    assert readiness["is_previously_contacted"] is True
    assert readiness["can_generate_draft"] is False


def test_08_fault_b_mark_sent_failure_before_save_candidate_repairs_on_retry(
    isolated_flow02_db_env, client, csrf_setup, monkeypatch
):
    """
    Fault B (FLOW-02 mark-sent):
    Inject SQLite I/O failure immediately BEFORE mark_candidate_contacted inside the atomic
    downstream BEGIN IMMEDIATE transaction after log_operator_manual_sent commits.
    """
    import sqlite3
    from sales_engine.candidates.candidate_store import CandidateStore

    db_path = isolated_flow02_db_env
    recip_email = "elena@flow02-fault-b.example"
    cid, _ = _seed_flow02_ready_candidate(db_path, "flow02-fault-b", recip_email)
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    rome_time = "2026-11-30 14:15:00"
    idemp = f"tb-fault-b-{uuid.uuid4().hex[:8]}"
    fault_hits = {"count": 0}

    def _fail_mark_candidate_contacted(*args, **kwargs):
        fault_hits["count"] += 1
        raise sqlite3.OperationalError("simulated I/O failure before mark_candidate_contacted")

    with monkeypatch.context() as mp:
        mp.setattr(CandidateStore, "mark_candidate_contacted", _fail_mark_candidate_contacted)
        first_resp = client.post(
            f"/sales/candidates/{cid}/mark-sent",
            data={
                "sender_account": "info@pybim.it",
                "recipient_email": recip_email,
                "sent_at": rome_time,
                "subject": "Manual Sent Fault B",
                "confirm_thunderbird_sent": "1",
                "idempotency_token": idemp,
                "csrf_token": csrf_token,
            },
            headers=headers,
            follow_redirects=False,
        )
        assert fault_hits["count"] == 1
        assert first_resp.status_code == 303
        assert "error=" in first_resp.headers.get("location", "").lower()

    # Downstream atomic rollback leaves historical_outreach_events empty while keeping durable manual_outreach_log
    pre_cand_store = CandidateStore(db_path=db_path)
    assert pre_cand_store.get_historical_outreach_for_candidate(cid) == []
    assert pre_cand_store.get_candidate(cid).historical_contact_status == "uncontacted"

    retry_resp = client.post(
        f"/sales/candidates/{cid}/mark-sent",
        data={
            "sender_account": "info@pybim.it",
            "recipient_email": recip_email,
            "sent_at": rome_time,
            "subject": "Manual Sent Fault B",
            "confirm_thunderbird_sent": "1",
            "idempotency_token": idemp,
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
    assert len(fresh_rev.list_manual_outreach_logs(cid)) == 1
    assert len(fresh_cand_store.get_historical_outreach_for_candidate(cid)) == 1
    assert reloaded_cand.historical_contact_status == "contacted"
    assert reloaded_cand.cold_outreach_allowed is False


def test_09_mark_sent_conflicts_void_resurrection_followup_and_db_drift(
    isolated_flow02_db_env, client, csrf_setup, monkeypatch
):
    """
    Covers 16C/F/G/H:
    - 16C: Conflicting candidate / recipient / sender for the same idempotency_token rejected cleanly.
    - 16F: Retrying with an already-voided idempotency_token never resurrects voided log; void respects suppression.
    - 16G: Legitimate second external follow-up send (distinct timestamp + token) permitted while preserving cold-outreach lock.
    - 16H: Legacy split-DB per-store recovery & centralized runtime database drift rejection before mutation.
    """
    from pathlib import Path
    from sales_engine.candidates.candidate_store import CandidateStore
    from sales_engine.db_resolver import ResolutionPolicy
    from sales_engine.db_runtime import resolve_database_runtime_config
    import backend.main as backend_main

    db_path = isolated_flow02_db_env
    recip_email = "elena@flow02-edge.example"
    cid, _ = _seed_flow02_ready_candidate(db_path, "flow02-edge", recip_email)
    cid2, _ = _seed_flow02_ready_candidate(db_path, "flow02-edge2", "other@flow02-edge2.example")
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]
    tok = f"tb-edge-{uuid.uuid4().hex[:8]}"

    # Seed valid mark-sent
    resp1 = client.post(
        f"/sales/candidates/{cid}/mark-sent",
        data={
            "sender_account": "info@pybim.it",
            "recipient_email": recip_email,
            "sent_at": "2026-11-30 15:00:00",
            "subject": "Initial TB Send",
            "confirm_thunderbird_sent": "1",
            "idempotency_token": tok,
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resp1.status_code == 303
    assert "successfully" in resp1.headers.get("location", "").lower()

    # 16C: Conflicting candidate_id with same idempotency_token -> rejected cleanly without second log
    resp_conflict = client.post(
        f"/sales/candidates/{cid2}/mark-sent",
        data={
            "sender_account": "info@pybim.it",
            "recipient_email": "other@flow02-edge2.example",
            "sent_at": "2026-11-30 15:05:00",
            "confirm_thunderbird_sent": "1",
            "idempotency_token": tok,
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resp_conflict.status_code == 303
    assert "error=" in resp_conflict.headers.get("location", "").lower()
    rev_store = ReviewStore(db_path=db_path)
    assert rev_store.list_manual_outreach_logs(cid2) == []

    # 16G: Legitimate follow-up communication with distinct timestamp & token succeeds without enabling cold outreach
    tok_followup = f"tb-followup-{uuid.uuid4().hex[:8]}"
    resp_followup = client.post(
        f"/sales/candidates/{cid}/mark-sent",
        data={
            "sender_account": "info@pybim.it",
            "recipient_email": recip_email,
            "sent_at": "2026-12-01 10:00:00",
            "subject": "Follow-up after reply",
            "confirm_thunderbird_sent": "1",
            "idempotency_token": tok_followup,
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resp_followup.status_code == 303
    assert "successfully" in resp_followup.headers.get("location", "").lower()
    assert len(rev_store.list_manual_outreach_logs(cid)) == 2
    assert CandidateStore(db_path=db_path).get_candidate(cid).cold_outreach_allowed is False

    # 16F: Void tok; retry using voided token MUST NOT resurrect voided log
    logs_cid = rev_store.list_manual_outreach_logs(cid)
    log_tok = next(l for l in logs_cid if l["external_ref"] == tok)
    void_resp = client.post(
        f"/sales/manual-sent/{log_tok['log_id']}/void",
        data={"void_reason": "Logged under wrong token", "csrf_token": csrf_token},
        headers=headers,
        follow_redirects=False,
    )
    assert void_resp.status_code == 303
    # Other active follow-up remains -> candidate stays contacted/locked!
    assert CandidateStore(db_path=db_path).get_candidate(cid).cold_outreach_allowed is False

    resurrect_resp = client.post(
        f"/sales/candidates/{cid}/mark-sent",
        data={
            "sender_account": "info@pybim.it",
            "recipient_email": recip_email,
            "sent_at": "2026-11-30 15:00:00",
            "confirm_thunderbird_sent": "1",
            "idempotency_token": tok,
            "csrf_token": csrf_token,
        },
        headers=headers,
        follow_redirects=False,
    )
    assert resurrect_resp.status_code == 303
    assert "error=" in resurrect_resp.headers.get("location", "").lower()
    assert rev_store.get_manual_outreach_log(log_tok["log_id"])["is_voided"] == 1

    # 16H-1: Real centralized runtime config mismatch fails closed with 503 before any mutation
    from backend.sales_ui.router import _resolve_shared_manual_send_db, _synchronize_manual_send_downstream
    from sales_engine.db_runtime import DatabaseConfigurationDriftError

    other_db = str(Path(db_path).parent / "drift_target.db")
    runtime_cfg = resolve_database_runtime_config(
        db_path=other_db,
        policy=ResolutionPolicy.STRICT_EXPLICIT,
    )
    stale_svcs = {"rev_store": rev_store, "cand_store": CandidateStore(db_path=db_path)}
    with monkeypatch.context() as mp:
        mp.setattr(backend_main, "get_active_http_db_runtime", lambda: runtime_cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            _resolve_shared_manual_send_db(stale_svcs)
        mp.setattr("backend.sales_ui.router.get_console_services", lambda: stale_svcs)
        drift_resp = client.post(
            f"/sales/candidates/{cid2}/mark-sent",
            data={
                "sender_account": "info@pybim.it",
                "recipient_email": "other@flow02-edge2.example",
                "sent_at": "2026-11-30 16:00:00",
                "confirm_thunderbird_sent": "1",
                "csrf_token": csrf_token,
            },
            headers=headers,
            follow_redirects=False,
        )
        assert drift_resp.status_code == 503
        assert rev_store.list_manual_outreach_logs(cid2) == []

    # 16H-2: Legacy split-DB stores resolve shared_db=None and synchronize idempotently per store
    split_rev_db = str(Path(db_path).parent / "split_rev.db")
    split_cand_db = str(Path(db_path).parent / "split_cand.db")
    split_rev = ReviewStore(db_path=split_rev_db)
    split_cand = CandidateStore(db_path=split_cand_db)
    split_cid = "cand:domain:split-db-cand.example"
    split_cand.save_candidate(CandidateCompany(
        candidate_id=split_cid,
        canonical_domain="split-db-cand.example",
        company_name="Split DB Studio",
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        cold_outreach_allowed=True,
        historical_contact_status="uncontacted",
    ))
    split_svcs = {"rev_store": split_rev, "cand_store": split_cand}
    assert _resolve_shared_manual_send_db(split_svcs) is None
    log_split = split_rev.log_operator_manual_sent(
        candidate_id=split_cid,
        sender_account="info@pybim.it",
        recipient_email="split@example.com",
        sent_at="2026-11-30 16:30:00",
        idempotency_token="split-tok-01",
    )
    _synchronize_manual_send_downstream(
        split_svcs,
        shared_db_path=None,
        candidate_id=split_cid,
        cand=split_cand.get_candidate(split_cid),
        log_id=log_split["log_id"],
        source_ref="operator_manual_confirmation:thunderbird",
        contact_name="Split DB Studio",
        contact_email="split@example.com",
        contacted_at="2026-11-30 16:30:00",
        channel="email",
        notes="Split DB sync",
    )
    assert len(split_cand.get_historical_outreach_for_candidate(split_cid)) == 1
    assert split_cand.get_candidate(split_cid).cold_outreach_allowed is False


def test_10_void_race_between_tx1_and_tx2_aborts_stale_downstream_sync(
    isolated_flow02_db_env, client, csrf_setup, monkeypatch
):
    """
    Deterministic concurrency & void-race regressions (Sections 7 & 8):
    1. If a confirmation is voided concurrently AFTER tx1 commits and BEFORE tx2 runs,
       tx2 MUST revalidate under BEGIN IMMEDIATE and abort without writing historical outreach
       or marking candidate contacted or resurrecting voided state.
    2. Concurrent downstream synchronization calls across separate SQLite connections
       converge to exactly one historical outreach record without deadlock or duplication.
    """
    import threading
    from sales_engine.candidates.candidate_store import CandidateStore
    from backend.sales_ui.router import _synchronize_manual_send_downstream

    db_path = isolated_flow02_db_env
    recip_email = "elena@void-race.example"
    cid, _ = _seed_flow02_ready_candidate(db_path, "void-race", recip_email)
    csrf_token = csrf_setup["token"]
    headers = csrf_setup["headers"]

    orig_sync = _synchronize_manual_send_downstream
    hook_state = {"called": 0, "error": None}

    def _void_before_tx2(*args, **kwargs):
        hook_state["called"] += 1
        log_id = kwargs["log_id"]
        # Separate ReviewStore / SQLite connection voids tx1's committed row right before tx2 acquires BEGIN IMMEDIATE
        def _void_worker():
            try:
                other_rev = ReviewStore(db_path=db_path)
                voided = other_rev.void_manual_outreach_log(
                    log_id,
                    void_reason="Concurrent void between tx1 and tx2",
                    voided_by="op_void",
                )
                assert voided is not None and voided["is_voided"] == 1
            except Exception as exc:
                hook_state["error"] = repr(exc)

        t = threading.Thread(target=_void_worker)
        t.start()
        t.join(timeout=10)
        return orig_sync(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("backend.sales_ui.router._synchronize_manual_send_downstream", _void_before_tx2)
        race_resp = client.post(
            f"/sales/candidates/{cid}/mark-sent",
            data={
                "sender_account": "info@pybim.it",
                "recipient_email": recip_email,
                "sent_at": "2026-11-30 17:00:00",
                "confirm_thunderbird_sent": "1",
                "idempotency_token": "tok-void-race-01",
                "csrf_token": csrf_token,
            },
            headers=headers,
            follow_redirects=False,
        )

    assert hook_state["called"] == 1
    assert hook_state["error"] is None
    assert race_resp.status_code == 303
    race_loc = urllib.parse.unquote(race_resp.headers.get("location", ""))
    assert "error=" in race_loc.lower()
    assert "voided" in race_loc.lower()

    rev_store = ReviewStore(db_path=db_path)
    cand_store = CandidateStore(db_path=db_path)
    logs = rev_store.list_manual_outreach_logs(cid)
    assert len(logs) == 1
    assert logs[0]["is_voided"] == 1
    assert cand_store.get_historical_outreach_for_candidate(cid) == []
    cand_after_void = cand_store.get_candidate(cid)
    assert cand_after_void.historical_contact_status == "uncontacted"
    assert cand_after_void.cold_outreach_allowed is True

    # Part 2: Concurrent tx2 synchronization across separate connections converges cleanly
    from pathlib import Path
    cid_sync, _ = _seed_flow02_ready_candidate(db_path, "conc-tx2-sync", "sync@example.com")
    conc_log = rev_store.log_operator_manual_sent(
        candidate_id=cid_sync,
        sender_account="info@pybim.it",
        recipient_email="sync@example.com",
        sent_at="2026-11-30 17:15:00",
        idempotency_token="tok-conc-tx2-01",
    )
    barrier = threading.Barrier(2)
    tx2_errors = []

    def _tx2_worker():
        try:
            s_rev = ReviewStore(db_path=db_path)
            s_cand = CandidateStore(db_path=db_path)
            barrier.wait()
            orig_sync(
                {"rev_store": s_rev, "cand_store": s_cand},
                shared_db_path=Path(db_path),
                candidate_id=cid_sync,
                cand=s_cand.get_candidate(cid_sync),
                log_id=conc_log["log_id"],
                source_ref="operator_manual_confirmation:thunderbird",
                contact_name="Concurrent Sync",
                contact_email="sync@example.com",
                contacted_at="2026-11-30 17:15:00",
                channel="email",
                notes="Concurrent tx2 test",
            )
        except Exception as exc:
            tx2_errors.append(repr(exc))

    w1 = threading.Thread(target=_tx2_worker)
    w2 = threading.Thread(target=_tx2_worker)
    w1.start()
    w2.start()
    w1.join(timeout=10)
    w2.join(timeout=10)
    assert not tx2_errors
    assert len(cand_store.get_historical_outreach_for_candidate(cid_sync)) == 1
    assert cand_store.get_candidate(cid_sync).cold_outreach_allowed is False
