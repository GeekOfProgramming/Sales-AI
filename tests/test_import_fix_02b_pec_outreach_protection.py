import pytest

from backend.schemas import (
    CompanyLead,
    ContactCandidate,
    EnrichedLead,
    ProviderUsageTracker,
    WebsiteProfile,
)
from sales_engine.enrichment.buyer_role_ranker import BuyerRoleRanker
from sales_engine.outreach.schemas import GenerateDraftsRequest, SenderProfile
from backend.sales_ui.router import evaluate_candidate_readiness
from sales_engine.candidates.candidate_store import CandidateStore, PEC_CONTACT_MARKER
from sales_engine.candidates.models import CandidateCompany, CompanyTier, DiscoveryStatus, QualificationOutcome
from sales_engine.enrichment.contact_enricher import ContactEnricher
from sales_engine.outreach.outreach_orchestrator import OutreachOrchestrator
from sales_engine.sending.approval_service import ApprovalService, compute_content_fingerprint
from sales_engine.sending.outbound_safeguards import OutboundSafeguardService, SafeguardViolationError
from sales_engine.sending.review_store import ReviewStore
from sales_engine.sending.schemas import StoredDraft
from sales_engine.sending.send_validator import SendValidator
from sales_engine.sending.suppression_store import SuppressionStore
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "import_fix_02b.db"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_path))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_path))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_path))
    monkeypatch.setenv("SALESAI_OPERATIONAL_DB_PATH", str(db_path))
    monkeypatch.setenv("TRUSTED_SENDER_EMAIL", "sales@pybim.it")

    store = CandidateStore(db_path=str(db_path))
    rev_store = ReviewStore(db_path=str(db_path))
    supp_store = SuppressionStore(review_store=rev_store)
    return {
        "db_path": db_path,
        "store": store,
        "rev_store": rev_store,
        "supp_store": supp_store,
    }


def _seed_company(store: CandidateStore, cid: str, name: str, domain: str):
    store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name=name,
            normalized_company_name=name.lower(),
            company_domain=domain,
            country="Italy",
            city="Bolzano",
            company_tier=CompanyTier.tier_1,
            discovery_status=DiscoveryStatus.qualified,
            qualification_outcome=QualificationOutcome.qualified_for_enrichment,
            fit_assessment="high",
            manual_review_decision="APPROVED",
            cold_outreach_allowed=True,
            historical_contact_status="uncontacted",
        )
    )


def test_01_verified_pec_only_company_is_blocked_everywhere(env):
    store: CandidateStore = env["store"]
    rev_store: ReviewStore = env["rev_store"]
    supp_store: SuppressionStore = env["supp_store"]

    cid = "cand:domain:peconly.it"
    _seed_company(store, cid, "PEC Only Studio", "peconly.it")
    store.save_contact(
        {
            "contact_id": "contact:peconly@pec.it",
            "work_email": "peconly@pec.it",
            "full_name": "PEC Only",
            "email_status": "unverified",
            "notes": PEC_CONTACT_MARKER,
        },
        candidate_id=cid,
    )
    # Verify PEC contact: must remain is_pec=True and stay ineligible
    store.record_contact_verification(
        candidate_id=cid,
        contact_id="contact:peconly@pec.it",
        work_email="peconly@pec.it",
        evidence_source="manual_test",
    )

    cand = store.get_candidate(cid)
    readiness = evaluate_candidate_readiness(
        cand, cand_store=store, suppression_svc=supp_store, rev_store=rev_store
    )
    assert readiness["has_verified_recipient"] is False
    assert readiness["can_generate_draft"] is False
    assert len(readiness["all_workspace_recipients"]) == 1
    rec0 = readiness["all_workspace_recipients"][0]
    assert rec0["work_email"] == "peconly@pec.it"
    assert rec0["email_status"] == "verified"
    assert rec0["is_pec"] is True
    assert rec0["is_eligible"] is False

    # OutreachOrchestrator must skip verified PEC
    ct = store.get_contact_by_id("contact:peconly@pec.it", candidate_id=cid)
    assert ct.is_pec is True
    assert ct.email_status == "verified"

    orch = OutreachOrchestrator()
    req = GenerateDraftsRequest(
        leads=[
            EnrichedLead(
                base_lead=CompanyLead(
                    company_name="PEC Only Studio",
                    company_domain="peconly.it",
                    qualified=True,
                ),
                best_contact=ct,
            )
        ],
        sender_profile=SenderProfile(
            sender_name="pyBIM",
            sender_company="pyBIM",
            sender_role="Director",
            sender_email="sales@pybim.it",
            value_proposition="BIM QA",
        ),
        website_profile={
            "company_name": "pyBIM",
            "domain": "pybim.it",
            "services": ["BIM"],
        },
    )
    resp = orch.generate_drafts(req)
    assert len(resp.drafts) == 0
    assert len(resp.skipped) == 1
    assert resp.skipped[0].reason == "pec_recipient_blocked"


def test_02_mixed_ordinary_and_pec_retains_ordinary_and_deprioritizes_pec(env):
    store: CandidateStore = env["store"]
    rev_store: ReviewStore = env["rev_store"]
    supp_store: SuppressionStore = env["supp_store"]

    cid = "cand:domain:mixedstudio.it"
    _seed_company(store, cid, "Mixed Studio S.r.l.", "mixedstudio.it")

    store.save_contact(
        {
            "contact_id": "contact:mixed@legalmail.it",
            "work_email": "mixed@legalmail.it",
            "full_name": "PEC Mailbox",
            "email_status": "verified",
            "email_confidence": 100,
            "notes": PEC_CONTACT_MARKER,
        },
        candidate_id=cid,
    )
    store.save_contact(
        {
            "contact_id": "contact:info@mixedstudio.it",
            "work_email": "info@mixedstudio.it",
            "full_name": "Mario Rossi",
            "job_title": "Technical Director",
            "email_status": "verified",
            "email_confidence": 100,
        },
        candidate_id=cid,
    )

    cand = store.get_candidate(cid)
    readiness = evaluate_candidate_readiness(
        cand, cand_store=store, suppression_svc=supp_store, rev_store=rev_store
    )
    assert readiness["has_verified_recipient"] is True
    assert readiness["recipient_readiness"]["status"] == "verified_recipient"
    usable_emails = [r["work_email"] for r in readiness["usable_recipients"]]
    assert usable_emails == ["info@mixedstudio.it"]
    # Both contacts remain preserved in workspace
    assert {r["work_email"] for r in readiness["all_workspace_recipients"]} == {
        "mixed@legalmail.it",
        "info@mixedstudio.it",
    }

    # ContactEnricher must rank ordinary contact ahead of verified PEC
    enricher = ContactEnricher(providers=[], ranker=BuyerRoleRanker(), tracker=ProviderUsageTracker())
    ranked = enricher.rank_contacts(
        [
            ContactCandidate(
                work_email="mixed@legalmail.it",
                email_status="verified",
                company_domain="mixedstudio.it",
                is_pec=True,
            ),
            ContactCandidate(
                work_email="info@mixedstudio.it",
                email_status="verified",
                company_domain="mixedstudio.it",
                job_title="Technical Director",
            ),
        ],
        domain="mixedstudio.it",
    )
    assert ranked[0].work_email == "info@mixedstudio.it"


def test_03_explicit_pec_draft_and_manual_override_blocked_without_deleting_contact(env):
    store: CandidateStore = env["store"]
    cid = "cand:domain:explicitpec.it"
    _seed_company(store, cid, "Explicit PEC Studio", "explicitpec.it")
    store.save_contact(
        {
            "contact_id": "contact:legal@custompecdomain.it",
            "work_email": "legal@custompecdomain.it",
            "full_name": "Explicit Label PEC",
            "email_status": "verified",
            "email_confidence": 100,
            "notes": PEC_CONTACT_MARKER,
        },
        candidate_id=cid,
    )

    with open_authenticated_test_client(env["db_path"]) as sess:
        # 1. Attempt generated draft selecting explicit PEC contact_id
        resp_gen = sess.client.post(
            f"/sales/candidates/{cid}/generate-draft",
            data=sess.csrf_form({"contact_id": "contact:legal@custompecdomain.it"}),
            headers=sess.csrf_headers(),
            follow_redirects=False,
        )
        assert resp_gen.status_code == 303
        assert "PEC" in resp_gen.headers.get("location", "")

        # 2. Attempt manual draft with explicit PEC email override (domain-based and label-based)
        for bad_email in ("legal@custompecdomain.it", "studio@pec.it"):
            resp_man = sess.client.post(
                f"/sales/candidates/{cid}/create-manual-draft",
                data=sess.csrf_form({
                    "recipient_email": bad_email,
                    "recipient_name": "Test",
                    "subject": "Test subject",
                    "body": "Test body",
                }),
                headers=sess.csrf_headers(),
                follow_redirects=False,
            )
            assert resp_man.status_code == 303
            assert "PEC" in resp_man.headers.get("location", "")

    # Contact must NOT be deleted or downgraded
    ct = store.get_contact_by_id("contact:legal@custompecdomain.it", candidate_id=cid)
    assert ct is not None
    assert ct.email_status == "verified"
    assert ct.is_pec is True


def test_04_ordinary_verified_workflow_and_approval_admission_bypass_prevention(env):
    store: CandidateStore = env["store"]
    rev_store: ReviewStore = env["rev_store"]
    db_path = env["db_path"]

    cid = "cand:domain:ordinaryfirm.it"
    _seed_company(store, cid, "Ordinary Firm", "ordinaryfirm.it")
    store.save_contact(
        {
            "contact_id": "contact:info@ordinaryfirm.it",
            "work_email": "info@ordinaryfirm.it",
            "full_name": "Ordinary Contact",
            "email_status": "verified",
            "email_confidence": 100,
        },
        candidate_id=cid,
    )
    store.save_contact(
        {
            "contact_id": "contact:custom-pec@ordinaryfirm.it",
            "work_email": "custom-pec@ordinaryfirm.it",
            "full_name": "Custom Label PEC",
            "email_status": "verified",
            "email_confidence": 100,
            "notes": PEC_CONTACT_MARKER,
        },
        candidate_id=cid,
    )

    # Ordinary verified contact works normally through OutboundSafeguardService & SendValidator
    safeguards = OutboundSafeguardService(db_path=str(db_path))
    assert safeguards.validate_recipients(["info@ordinaryfirm.it"]) == ["info@ordinaryfirm.it"]

    # ApprovalService blocks domain-based PEC
    approval_svc = ApprovalService(rev_store)
    pec_draft = StoredDraft(
        draft_id="dr_pec_domain",
        revision=1,
        lead_id=cid,
        contact_id="contact:x@pec.it",
        recipient_name="PEC",
        recipient_title="PEC",
        recipient_email="x@pec.it",
        sender_name="pyBIM",
        sender_email="sales@pybim.it",
        subject="Short valid subject",
        body="Short valid body text.",
        content_hash="hash_pec_domain_1",
        service_used="manual",
    )
    rev_store.save_draft(pec_draft)
    with pytest.raises(ValueError, match="pec_recipient_blocked"):
        approval_svc.approve_draft("dr_pec_domain", 1, reviewer="op")

    # OutboundSafeguards blocks both domain-based PEC and label-based PEC in candidate_contacts
    with pytest.raises(SafeguardViolationError, match="pec_recipient_blocked"):
        safeguards.validate_recipients(["x@pec.it"])
    with pytest.raises(SafeguardViolationError, match="pec_recipient_blocked"):
        safeguards.validate_recipients(["custom-pec@ordinaryfirm.it"])

    # SendValidator blocks PEC at pre-send boundary even if approval_status was forced to approved
    pec_draft.approval_status = "approved"
    pec_draft.outreach_status = "approved"
    pec_draft.approved_content_hash = compute_content_fingerprint(pec_draft)
    ok, reason, _ = SendValidator.validate_pre_send(
        pec_draft,
        suppression_store=env["supp_store"],
        trusted_sender_email="sales@pybim.it",
        dry_run=True,
    )
    assert ok is False
    assert reason == "pec_recipient_blocked"

    # Custom ordinary-looking domain with persisted PEC marker is ALSO blocked at ApprovalService & SendValidator
    custom_pec_draft = StoredDraft(
        draft_id="dr_pec_custom_dom",
        revision=1,
        lead_id=cid,
        contact_id="contact:custom-pec@ordinaryfirm.it",
        recipient_name="Custom Label PEC",
        recipient_title="PEC",
        recipient_email="custom-pec@ordinaryfirm.it",
        sender_name="pyBIM",
        sender_email="sales@pybim.it",
        subject="Short valid subject",
        body="Short valid body text.",
        content_hash="hash_pec_custom_1",
        service_used="manual",
    )
    rev_store.save_draft(custom_pec_draft)
    with pytest.raises(ValueError, match="pec_recipient_blocked"):
        approval_svc.approve_draft("dr_pec_custom_dom", 1, reviewer="op")

    custom_pec_draft.approval_status = "approved"
    custom_pec_draft.outreach_status = "approved"
    custom_pec_draft.approved_content_hash = compute_content_fingerprint(custom_pec_draft)
    ok2, reason2, _ = SendValidator.validate_pre_send(
        custom_pec_draft,
        suppression_store=env["supp_store"],
        trusted_sender_email="sales@pybim.it",
        dry_run=True,
    )
    assert ok2 is False
    assert reason2 == "pec_recipient_blocked"
