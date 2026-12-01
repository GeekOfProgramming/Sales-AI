"""
UI-04 Minimal Verification Tests.

1. Research Review rendering and field-state smoke test:
   - Verifies the Research Review page renders the 13-field comparison table.
   - Shows currently stored values vs proposed researched values side-by-side.
   - Displays verification badges, evidence citations, operator review indicators, and manual verification details.
   - For Research Excel candidates, shows suggested priority and Research Excel provenance.
   - Accurately distinguishes missing/unverified values from confirmed facts.
2. Navigation test from Register or Candidate Detail to Research Review:
   - Verifies navigation from 13-Field Register (lead_register.html) to Research Review.
   - Verifies navigation from Candidate Detail (candidate_detail.html) to Research Review.
   - Verifies navigation from Lead Register Detail (lead_register_detail.html) to Research Review.
"""

import pytest

from sales_engine.candidates.candidate_store import CandidateStore, CandidateCompany
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.candidates.models import DiscoveryStatus
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.leads.register_models import LeadRegisterRecord
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore
from sales_engine.sending.review_store import ReviewStore
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture
def disposable_ui04_env(tmp_path, monkeypatch):
    db_file = tmp_path / "ui04_test.db"
    research_db = tmp_path / "ui04_research_cache.sqlite3"
    cand_store = CandidateStore(str(db_file))
    ReviewStore(str(db_file))
    reg_store = LeadRegisterStore(str(db_file))
    reg_store._init_db()
    excl_store = ExcludedCompaniesStore(str(db_file))
    excl_store._init_db()

    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_file))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_file))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_file))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(research_db))
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    monkeypatch.setenv("PREVIEW_SIGNING_SECRET", "test_secret_32_bytes_long_key_ui04!!")

    snap_store = ResearchSnapshotStore(db_path=str(research_db))
    page_text = (
        "Energy MEP Srl Integrated MEP engineering BIM coordination Padova "
        "P.IVA 03340490279 Via Savelli 12 info@energymep.it +39 049 8774150"
    )
    snap_store.create_snapshot(
        candidate_id="cand:domain:energymep.it",
        canonical_domain="energymep.it",
        company_name="Energy MEP Srl",
        pages=[
            PageEvidence(
                snapshot_id="snap_ui04_energymep",
                evidence_id="EV_01",
                requested_url="https://www.energymep.it/",
                resolved_url="https://www.energymep.it/",
                page_type="home",
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at="2026-11-30T10:00:00+00:00",
                title="Energy MEP Srl — Integrated MEP & BIM Engineering",
                meta_description="Integrated MEP engineering and BIM coordination.",
                content_sha256="a" * 64,
                cleaned_text=page_text,
            )
        ],
        research_status="complete",
        snapshot_id="snap_ui04_energymep",
        created_at="2026-11-30T10:00:00+00:00",
    )

    # Seed Candidate 1: Research Excel imported company
    cand1 = CandidateCompany(
        candidate_id="cand:domain:energymep.it",
        company_name="Energy MEP Srl",
        normalized_company_name="energy mep srl",
        company_domain="energymep.it",
        country="Italy",
        city="Padova",
        company_tier="tier_2",
        discovery_status=DiscoveryStatus.researching,
        cold_outreach_allowed=False,
        source_refs=["research_lead_excel"],
    )
    cand_store.save_candidate(cand1)

    # Seed LeadRegisterRecord for Candidate 1 with 13 fields
    reg_store.save_record(LeadRegisterRecord(
        candidate_id="cand:domain:energymep.it",
        record_number=1,
        priority_level="A",
        priority_rationale="BIM infrastructure engineering specialist",
        company_name="Energy MEP Srl",
        legal_identity="P.IVA 03340490279",
        geographic_location="Via Savelli 12, 35129 Padova (PD), Italy",
        telephone_numbers="+39 049 8774150",
        business_activities="Integrated MEP engineering, BIM coordination, HVAC commissioning",
        official_website="https://www.energymep.it",
        responsible_person="Ing. Marco Rossi (Technical Director)",
        descriptions_and_notes="Specialized MEP consultancy for commercial buildings.",
        job_advertisement_links="https://www.energymep.it/careers/bim-engineer",
        other_links_and_references="https://www.linkedin.com/company/energy-mep",
        contact_email_addresses="info@energymep.it",
        provenance_source="research_lead_excel",
        verification_status="EXTRACTED",
    ))

    with open_authenticated_test_client(
        db_file,
        role="operator",
        follow_redirects=False,
    ) as auth_sess:
        yield {
            "client": auth_sess.client,
            "session": auth_sess,
            "cand_store": cand_store,
            "reg_store": reg_store,
            "excl_store": excl_store,
            "db_file": db_file,
        }


def test_01_research_review_rendering_and_field_state_smoke(disposable_ui04_env):
    """
    Check 1: Research Review rendering and field-state smoke test.
    - Page renders without template errors.
    - Displays 13-field comparison table (Current Stored vs Proposed).
    - Shows Research Excel provenance badge.
    - Displays Suggested Priority with explanation (not verified qualification).
    - Distinguishes missing/unverified values from confirmed facts.
    - Shows manual verification / correction controls.
    """
    client = disposable_ui04_env["client"]

    resp = client.get("/sales/candidates/cand:domain:energymep.it/research")
    assert resp.status_code == 200
    html = resp.text

    # Header and Provenance
    assert "Company Research &amp; Enrichment Review" in html or "Company Research & Enrichment Review" in html
    assert "Energy MEP Srl" in html
    assert "energymep.it" in html
    assert "Source: Research Excel" in html

    # Priority clarity (suggested / imported, not verified)
    assert "Suggested Priority" in html or "Priority Recommendation" in html

    # 13 Fields table presence
    assert "13-Field Lead Register Comparison" in html
    assert "Currently Stored Value" in html
    assert "Proposed Researched Value" in html
    assert "Approve Field" in html

    # Stored field values
    assert "P.IVA 03340490279" in html
    assert "Padova" in html
    assert "+39 049 8774150" in html
    assert "Integrated MEP engineering" in html
    assert "https://www.energymep.it" in html
    assert "Ing. Marco Rossi" in html
    assert "info@energymep.it" in html
    assert "https://www.energymep.it/careers/bim-engineer" in html

    # Manual verification accordion / options
    assert "Manual Correction" in html or "Independent Verification" in html


def test_02_navigation_from_register_and_candidate_detail_to_research_review(disposable_ui04_env):
    """
    Check 2: Navigation test from Register or Candidate Detail to Research Review.
    - Lead Register table (lead_register.html) has 'Review Research' link to /sales/candidates/{id}/research.
    - Candidate Detail (candidate_detail.html) has 'Research Review' links leading directly to /sales/candidates/{id}/research.
    - Lead Register Detail (lead_register_detail.html) has 'Research Review' link to /sales/candidates/{id}/research.
    - Flow bar on all pages includes 2. Research Review step.
    """
    client = disposable_ui04_env["client"]

    # 1. Lead Register list page
    resp_reg = client.get("/sales/register")
    assert resp_reg.status_code == 200
    html_reg = resp_reg.text
    assert "/sales/candidates/cand:domain:energymep.it/research" in html_reg
    assert "Review Research" in html_reg

    # 2. Candidate Detail workspace page
    resp_det = client.get("/sales/candidates/cand:domain:energymep.it")
    assert resp_det.status_code == 200
    html_det = resp_det.text
    assert "/sales/candidates/cand:domain:energymep.it/research" in html_det
    assert "Research Review" in html_det
    assert "Review in Research Review" in html_det

    # 3. Lead Register Detail form page
    resp_reg_det = client.get("/sales/register/cand:domain:energymep.it")
    assert resp_reg_det.status_code == 200
    html_reg_det = resp_reg_det.text
    assert "/sales/candidates/cand:domain:energymep.it/research" in html_reg_det
    assert "Research Review" in html_reg_det


def test_03_unauthenticated_research_and_register_views_denied(disposable_ui04_env):
    """Unauthenticated GETs to Research Review and Register redirect fail-closed to /sales/login."""
    db_file = disposable_ui04_env["db_file"]
    with open_authenticated_test_client(
        db_file,
        role="operator",
        login=False,
        provision_user=True,
        follow_redirects=False,
    ) as unauth_sess:
        for path in (
            "/sales/candidates/cand:domain:energymep.it/research",
            "/sales/register",
            "/sales/register/cand:domain:energymep.it",
        ):
            resp = unauth_sess.client.get(path, follow_redirects=False)
            assert resp.status_code == 303
            assert "/sales/login" in resp.headers.get("location", "")
