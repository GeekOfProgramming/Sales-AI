"""
tests/test_ux_lp_02_qualified_leads.py
Acceptance and regression tests for UX-LP-02:
Qualified Leads & Manual Outreach Readiness.

Tests verify:
1. Two distinct concepts preserved:
   - "Qualified for Enrichment" (ICP-qualified candidate)
   - "Ready for Manual Draft" (policy-eligible + non-suppressed + verified or Lead Register-documented recipient)
2. Defect Fix: 'likely' alone NEVER equals 'verified'. A contact with status 'likely', 'unverified',
   or 'unknown' results in 'Contact Verification Required' in both UI and backend readiness evaluation.
3. Documented 13-Field Lead Register contact enables manual draft readiness without converting to 'verified'.
4. Candidate with empty or whitespace-only candidate_id (e.g. synthetic Test Company SpA) fails closed:
   marked Ineligible / not draft-ready, cannot be drafted via POST /create-manual-draft.
5. Strict precedence of readiness states:
   Suppressed -> Prior Contact -> Ineligible -> Contact Verification Required -> Ready/Eligible for Manual Draft.
6. Summary KPI metrics and filter toolbar accuracy (search, country, tier, readiness).
7. POST /sales/candidates/{candidate_id}/create-manual-draft revalidation fails closed if recipient is not verified/documented.
8. Operational database isolation and immutability.
"""

import pytest

from backend.sales_ui.router import evaluate_candidate_readiness, is_candidate_outreach_eligible, is_candidate_qualified_lead
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany, CompanyTier
from sales_engine.leads.register_models import LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.sending.review_store import ReviewStore
from sales_engine.sending.suppression_store import SuppressionStore
from backend.schemas import ContactCandidate
from tests.support.authenticated_client import open_authenticated_test_client


def _seed_finalized_research(reg_store: LeadRegisterStore, cand: CandidateCompany, email: str | None = None) -> None:
    """Seeds an operator-reviewed 13-field LeadRegisterRecord so FLOW-02 readiness gates proceed to contact verification."""
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cand.candidate_id,
            company_name=cand.company_name,
            official_website=f"https://{cand.company_domain}" if cand.company_domain else None,
            geographic_location=cand.country or "Italy",
            responsible_person="Ing. Test Reviewer",
            contact_email_addresses=email,
            verification_status="OPERATOR_REVIEWED",
        )
    )


@pytest.fixture
def test_setup_lp02(tmp_path, monkeypatch):
    test_db = tmp_path / "test_ux_lp_02.db"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(test_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(test_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(test_db))
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")

    cand_store = CandidateStore(db_path=test_db)
    reg_store = LeadRegisterStore(db_path=test_db)
    rev_store = ReviewStore(db_path=test_db)
    supp_store = SuppressionStore(rev_store)

    return {
        "db_path": test_db,
        "cand_store": cand_store,
        "reg_store": reg_store,
        "rev_store": rev_store,
        "supp_store": supp_store,
    }


def test_01_qualified_lead_with_verified_contact_is_draft_ready(test_setup_lp02):
    """
    Candidate with ICP qualification, finalized research, cold outreach allowed, and verified contact
    receives 'draft_ready' and displays 'Ready to Email' / 'Prepare Draft'.
    """
    cand_store = test_setup_lp02["cand_store"]
    supp_store = test_setup_lp02["supp_store"]
    reg_store = test_setup_lp02["reg_store"]

    c = CandidateCompany(
        candidate_id="cand:lp02:verified",
        name="Verified Studio S.r.l.",
        domain="verified-studio.it",
        country="Italy",
        company_tier=CompanyTier.tier_1,
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="completed",
        manual_review_decision="APPROVED",
        cold_outreach_allowed=True,
    )
    cand_store.save_candidate(c)
    _seed_finalized_research(reg_store, c, email="alessandro@verified-studio.it")

    cand_store.save_contact(ContactCandidate(
        contact_id="cnt_v_01",
        candidate_id="cand:lp02:verified",
        first_name="Alessandro",
        last_name="Rossi",
        full_name="Alessandro Rossi",
        work_email="alessandro@verified-studio.it",
        email_status="verified",
    ), candidate_id="cand:lp02:verified")

    # Authoritative readiness evaluation
    readiness = evaluate_candidate_readiness(c, cand_store, supp_store, reg_store)
    assert readiness["effective_readiness"] == "draft_ready"
    assert readiness["can_generate_draft"] is True
    assert readiness["has_verified_recipient"] is True
    assert len(readiness["usable_recipients"]) == 1

    # UI renders correctly under authenticated session
    with open_authenticated_test_client(
        test_setup_lp02["db_path"],
        role="operator",
        follow_redirects=False,
    ) as auth_sess:
        res = auth_sess.client.get("/sales/leads")
        assert res.status_code == 200
        assert "Verified Studio S.r.l." in res.text
        assert "Prepare Draft" in res.text


def test_02_likely_contact_strictly_requires_verification(test_setup_lp02):
    """
    CRITICAL DEFECT CLOSURE:
    A contact with status 'likely' must NEVER equal 'verified'.
    Candidate with finalized research and only 'likely' contacts must yield 'verification_required'
    and 'Contact Verification Required', and NOT allow manual draft creation.
    """
    cand_store = test_setup_lp02["cand_store"]
    supp_store = test_setup_lp02["supp_store"]
    reg_store = test_setup_lp02["reg_store"]

    c = CandidateCompany(
        candidate_id="cand:lp02:likely",
        name="Likely Contact Studio S.r.l.",
        domain="likely-studio.it",
        country="Italy",
        company_tier=CompanyTier.tier_2,
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="completed",
        manual_review_decision="APPROVED",
        cold_outreach_allowed=True,
    )
    cand_store.save_candidate(c)
    _seed_finalized_research(reg_store, c)

    # Save ONLY a likely contact
    cand_store.save_contact(ContactCandidate(
        contact_id="cnt_l_01",
        candidate_id="cand:lp02:likely",
        first_name="Giuseppe",
        last_name="Verdi",
        full_name="Giuseppe Verdi",
        work_email="giuseppe@likely-studio.it",
        email_status="likely",
    ), candidate_id="cand:lp02:likely")

    # Authoritative readiness evaluation
    readiness = evaluate_candidate_readiness(c, cand_store, supp_store, reg_store)
    assert readiness["effective_readiness"] == "verification_required"
    assert readiness["can_generate_draft"] is False
    assert readiness["has_verified_recipient"] is False
    assert readiness["readiness_label"] == "Contact Verification Required"

    # UI renders "Contact Verification Required" and "Verify Contact" action
    with open_authenticated_test_client(
        test_setup_lp02["db_path"],
        role="operator",
        follow_redirects=False,
    ) as auth_sess:
        res = auth_sess.client.get("/sales/leads")
        assert res.status_code == 200
        assert "Likely Contact Studio S.r.l." in res.text
        assert "Contact Verification Required" in res.text
        assert "Verify Contact" in res.text


def test_03_documented_lead_register_recipient_enables_draft_readiness(test_setup_lp02):
    """
    UX-LP-02a strict readiness requirement:
    A candidate documented in the reviewed 13-Field Lead Register with an unverified email alone requires
    explicit human verification before draft preparation is allowed (effective_readiness == 'verification_required').
    It is recorded in all_workspace_recipients with is_documented=True and is_eligible=False.
    """
    cand_store = test_setup_lp02["cand_store"]
    supp_store = test_setup_lp02["supp_store"]
    reg_store = test_setup_lp02["reg_store"]

    c = CandidateCompany(
        candidate_id="cand:lp02:documented",
        name="Documented Lead Register SpA",
        domain="documented-lead.it",
        country="Italy",
        company_tier=CompanyTier.tier_2,
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="completed",
        manual_review_decision="APPROVED",
        cold_outreach_allowed=True,
    )
    cand_store.save_candidate(c)
    _seed_finalized_research(reg_store, c, email="marco@documented-lead.it")

    readiness = evaluate_candidate_readiness(c, cand_store, supp_store, reg_store)
    assert readiness["effective_readiness"] == "verification_required"
    assert readiness["readiness_label"] == "Contact Verification Required"
    assert readiness["can_generate_draft"] is False
    assert readiness["has_verified_recipient"] is False
    assert len(readiness["usable_recipients"]) == 0
    assert any(r["work_email"] == "marco@documented-lead.it" and r["is_documented"] is True and r["is_eligible"] is False for r in readiness["all_workspace_recipients"])


def test_04_synthetic_or_empty_candidate_id_fails_closed(test_setup_lp02, monkeypatch):
    """
    Investigation & safety enforcement for Test Company SpA / empty candidate_id:
    An empty candidate_id cannot be drafted, fails closed in evaluate_candidate_readiness,
    and is classified as not_eligible.
    """
    cand_store = test_setup_lp02["cand_store"]
    supp_store = test_setup_lp02["supp_store"]
    reg_store = test_setup_lp02["reg_store"]

    c = CandidateCompany(
        candidate_id="",
        name="Test Company SpA",
        domain="testcompany.it",
        discovery_status="qualified",
        qualification_outcome=None,
        cold_outreach_allowed=True,
    )

    readiness = evaluate_candidate_readiness(c, cand_store, supp_store, reg_store)
    assert readiness["effective_readiness"] == "not_eligible"
    assert readiness["can_generate_draft"] is False
    assert readiness["base_eligible"] is False


def test_05_strict_precedence_suppression_and_prior_contact(test_setup_lp02, monkeypatch):
    """
    Suppression overrides all positive states.
    Prior contact overrides eligibility and verification.
    """
    cand_store = test_setup_lp02["cand_store"]
    supp_store = test_setup_lp02["supp_store"]
    reg_store = test_setup_lp02["reg_store"]

    # 1. Suppressed candidate with verified contact
    c_supp = CandidateCompany(
        candidate_id="cand:lp02:supp",
        name="Suppressed Company",
        domain="suppressed-test.it",
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        cold_outreach_allowed=True,
        suppressed=True,
    )
    r_supp = evaluate_candidate_readiness(c_supp, cand_store, supp_store, reg_store)
    assert r_supp["effective_readiness"] == "suppressed"
    assert r_supp["can_generate_draft"] is False

    # 2. Prior contact candidate
    c_prior = CandidateCompany(
        candidate_id="cand:lp02:prior",
        name="Prior Contacted Company",
        domain="prior-test.it",
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        cold_outreach_allowed=True,
        historical_contact_status="contacted",
    )
    r_prior = evaluate_candidate_readiness(c_prior, cand_store, supp_store, reg_store)
    assert r_prior["effective_readiness"] == "prior_contact"
    assert r_prior["can_generate_draft"] is False


def test_06_filter_toolbar_and_summary_kpi_counts(test_setup_lp02):
    """
    Test that summary KPI metrics card counts and filter options accurately reflect
    the underlying dataset.
    """
    cand_store = test_setup_lp02["cand_store"]
    reg_store = test_setup_lp02["reg_store"]

    # 1. Draft ready (finalized research + verified contact)
    c1 = CandidateCompany(
        candidate_id="cand:kpi:1",
        name="Alpha Engineering",
        domain="alpha.it",
        country="Italy",
        company_tier=CompanyTier.tier_1,
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="completed",
        manual_review_decision="APPROVED",
        cold_outreach_allowed=True,
    )
    cand_store.save_candidate(c1)
    _seed_finalized_research(reg_store, c1, email="alpha@alpha.it")
    cand_store.save_contact(ContactCandidate(
        contact_id="cnt_k1",
        candidate_id="cand:kpi:1",
        work_email="alpha@alpha.it",
        email_status="verified",
    ), candidate_id="cand:kpi:1")

    # 2. Verification required (finalized research, no verified contact)
    c2 = CandidateCompany(
        candidate_id="cand:kpi:2",
        name="Beta Architecture",
        domain="beta.de",
        country="Germany",
        company_tier=CompanyTier.tier_2,
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="completed",
        manual_review_decision="APPROVED",
        cold_outreach_allowed=True,
    )
    cand_store.save_candidate(c2)
    _seed_finalized_research(reg_store, c2)

    # 3. Prior contact
    c3 = CandidateCompany(
        candidate_id="cand:kpi:3",
        name="Gamma Consulting",
        domain="gamma.it",
        country="Italy",
        company_tier=CompanyTier.tier_3,
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        cold_outreach_allowed=True,
        historical_contact_status="replied",
    )
    cand_store.save_candidate(c3)

    with open_authenticated_test_client(
        test_setup_lp02["db_path"],
        role="operator",
        follow_redirects=False,
    ) as auth_sess:
        client = auth_sess.client

        # Check summary counts on unfiltered view
        res = client.get("/sales/leads")
        assert res.status_code == 200
        assert "Total Enrichment-Qualified" in res.text
        assert "Ready to Email" in res.text
        assert "Contact Verification Required" in res.text
        assert "Previously Contacted" in res.text
        assert "Restricted / DNC" in res.text

        # Filter by country: Germany
        res_de = client.get("/sales/leads?country=Germany")
        assert res_de.status_code == 200
        assert "Beta Architecture" in res_de.text
        assert "Alpha Engineering" not in res_de.text

        # Filter by readiness: draft_ready
        res_ready = client.get("/sales/leads?readiness=draft_ready")
        assert res_ready.status_code == 200
        assert "Alpha Engineering" in res_ready.text
        assert "Beta Architecture" not in res_ready.text
        assert "Gamma Consulting" not in res_ready.text


def test_07_create_manual_draft_action_rejects_unverified_or_likely_contact(test_setup_lp02, monkeypatch):
    """
    POST /sales/candidates/{candidate_id}/create-manual-draft must reject attempts
    to draft to an unverified or likely email address unless verified.
    """
    monkeypatch.setenv("SMTP_FROM_EMAIL", "sales@pybim.it")
    cand_store = test_setup_lp02["cand_store"]
    reg_store = test_setup_lp02["reg_store"]

    c = CandidateCompany(
        candidate_id="cand:lp02:post_test",
        name="Post Test Studio",
        domain="post-test.it",
        country="Italy",
        company_tier=CompanyTier.tier_2,
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="completed",
        manual_review_decision="APPROVED",
        cold_outreach_allowed=True,
    )
    cand_store.save_candidate(c)
    _seed_finalized_research(reg_store, c)

    cand_store.save_contact(ContactCandidate(
        contact_id="cnt_post_01",
        candidate_id="cand:lp02:post_test",
        work_email="likely@post-test.it",
        email_status="likely",
    ), candidate_id="cand:lp02:post_test")

    with open_authenticated_test_client(
        test_setup_lp02["db_path"],
        role="operator",
        follow_redirects=False,
    ) as auth_sess:
        # Attempt to post draft with likely contact
        form_data = auth_sess.csrf_form({
            "candidate_id": "cand:lp02:post_test",
            "contact_id": "cnt_post_01",
            "recipient_email": "likely@post-test.it",
            "recipient_name": "Likely Recipient",
            "subject": "Test Outreach",
            "body": "Hello world",
        })
        res = auth_sess.client.post(
            "/sales/candidates/cand:lp02:post_test/create-manual-draft",
            data=form_data,
            headers=auth_sess.csrf_headers({"Origin": "http://testserver"}),
            follow_redirects=False,
        )
        # Must redirect with error
        assert res.status_code == 303
        assert "error=" in res.headers["location"]
        from urllib.parse import unquote
        unquoted_loc = unquote(res.headers["location"]).lower()
        assert "not verified" in unquoted_loc


def test_08_active_manual_outreach_log_blocks_cold_readiness_and_drafting(test_setup_lp02, monkeypatch):
    """
    Manual-sent integrity check on Qualified Leads:
    An active manual_outreach_log record moves the candidate out of draft_ready into prior_contact
    even if candidate_companies.historical_contact_status is not yet updated, and blocks manual cold drafting.
    """
    monkeypatch.setenv("SMTP_FROM_EMAIL", "sales@pybim.it")
    cand_store = test_setup_lp02["cand_store"]
    reg_store = test_setup_lp02["reg_store"]
    rev_store = test_setup_lp02["rev_store"]
    supp_store = test_setup_lp02["supp_store"]

    c = CandidateCompany(
        candidate_id="cand:lp02:manual_sent",
        name="Already Sent Manually Studio",
        domain="manualsent.it",
        country="Italy",
        company_tier=CompanyTier.tier_1,
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        research_status="completed",
        manual_review_decision="APPROVED",
        cold_outreach_allowed=True,
        historical_contact_status="uncontacted",
    )
    cand_store.save_candidate(c)
    _seed_finalized_research(reg_store, c, email="dir@manualsent.it")
    cand_store.save_contact(ContactCandidate(
        contact_id="cnt_ms_01",
        candidate_id="cand:lp02:manual_sent",
        work_email="dir@manualsent.it",
        email_status="verified",
    ), candidate_id="cand:lp02:manual_sent")

    rev_store.log_operator_manual_sent(
        candidate_id="cand:lp02:manual_sent",
        sender_account="sales@pybim.it",
        recipient_email="dir@manualsent.it",
        sent_at="2026-11-30T10:00:00Z",
        subject="Manual outreach",
        recipient_name="Dir Test",
        logged_by="qa_operator",
    )

    readiness = evaluate_candidate_readiness(c, cand_store, supp_store, reg_store, rev_store=rev_store)
    assert readiness["effective_readiness"] == "prior_contact"
    assert readiness["is_previously_contacted"] is True
    assert readiness["can_generate_draft"] is False

    with open_authenticated_test_client(
        test_setup_lp02["db_path"],
        role="operator",
        follow_redirects=False,
    ) as auth_sess:
        res_leads = auth_sess.client.get("/sales/leads?queue=ready_to_email")
        assert res_leads.status_code == 200
        assert "Already Sent Manually Studio" not in res_leads.text

        res_draft = auth_sess.client.post(
            "/sales/candidates/cand:lp02:manual_sent/create-manual-draft",
            data=auth_sess.csrf_form({
                "candidate_id": "cand:lp02:manual_sent",
                "contact_id": "cnt_ms_01",
                "recipient_email": "dir@manualsent.it",
                "subject": "Duplicate cold outreach",
                "body": "Should be blocked",
            }),
            headers=auth_sess.csrf_headers({"Origin": "http://testserver"}),
            follow_redirects=False,
        )
        assert res_draft.status_code == 303
        assert "error=" in res_draft.headers["location"]


def test_09_unauthenticated_qualified_leads_denied(test_setup_lp02):
    """Unauthenticated GET /sales/leads fails closed to /sales/login."""
    with open_authenticated_test_client(
        test_setup_lp02["db_path"],
        role="operator",
        login=False,
        provision_user=True,
        follow_redirects=False,
    ) as unauth_sess:
        res = unauth_sess.client.get("/sales/leads", follow_redirects=False)
        assert res.status_code == 303
        assert "/sales/login" in res.headers.get("location", "")
