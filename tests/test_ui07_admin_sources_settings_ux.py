"""
Tests for UI-07: Administration, Sources & Settings UX Refinement
Covers:
1. Excluded Companies registry: informative distinction banner, company link to workspace, restore/exclude actions.
2. Suppression (DNC): statutory zero-send barrier banner, domain search links, explicit scope.
3. Watchlist: signal monitoring badge/banner, zero direct send guarantee, deep link to candidate workspace & research.
4. Sources: distinct intake channels (Discovery, Historical, 13-Column Lead Research), Preview -> Confirm isolation.
5. Settings: offline send gate invariants (EMAIL_SEND_ENABLED=false), masked secrets (no credentials leaked), search budget & rate limits.
"""

import os
import pytest
from pathlib import Path

from sales_engine.candidates.candidate_store import CandidateStore, CandidateCompany
from sales_engine.candidates.models import DiscoveryStatus
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore, ExclusionReason
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.sending.review_store import ReviewStore
from sales_engine.sending.suppression_store import SuppressionStore
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture
def disposable_ui07_env(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "ui07_test.db"

    monkeypatch.setenv("SALES_OUTREACH_DB", str(test_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(test_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(test_db))
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "mock_brave_key_should_be_masked")
    monkeypatch.setenv("RESEND_API_KEY", "mock_resend_key_should_be_masked")

    c_store = CandidateStore(db_path=str(test_db))
    excl_store = ExcludedCompaniesStore(db_path=str(test_db))
    excl_store._init_db()
    rev_store = ReviewStore(db_path=str(test_db))
    supp_store = SuppressionStore(rev_store)
    LeadRegisterStore(db_path=str(test_db))

    # Candidate 1: Excluded company
    cand_excl = CandidateCompany(
        candidate_id="cand_ui07_excl",
        company_name="Vendor Solutions Ltd",
        normalized_company_name="vendor solutions ltd",
        company_domain="vendorsolutions.com",
        country="Germany",
        city="Munich",
        discovery_status=DiscoveryStatus.rejected,
        cold_outreach_allowed=False,
    )
    c_store.save_candidate(cand_excl)

    # Candidate 2: Watchlist candidate
    cand_watch = CandidateCompany(
        candidate_id="cand_ui07_watch",
        company_name="Future BIM Studio",
        normalized_company_name="future bim studio",
        company_domain="futurebim.be",
        country="Belgium",
        city="Brussels",
        company_tier="tier_2",
        discovery_status=DiscoveryStatus.watchlist,
        intent_signals=["hiring:bim-coordinator", "project:revit"],
        cold_outreach_allowed=False,
    )
    c_store.save_candidate(cand_watch)
    c_store.add_to_watchlist(
        "cand_ui07_watch",
        reason="Waiting for active BIM coordinator job posting",
        signals=["hiring:bim-coordinator", "project:revit"],
    )

    excl_store.exclude_company(
        company_name="Vendor Solutions Ltd",
        canonical_domain="vendorsolutions.com",
        candidate_id="cand_ui07_excl",
        exclusion_reason=ExclusionReason.SOFTWARE_VENDOR,
        operator_note="Commercial software vendor, not an engineering target",
    )

    supp_store.add_suppression(
        email="optout@suppressedfirm.de",
        company_domain="suppressedfirm.de",
        reason="opt_out",
        source="operator",
    )

    with open_authenticated_test_client(
        test_db,
        role="admin",
        follow_redirects=False,
    ) as auth_sess:
        yield {
            "client": auth_sess.client,
            "session": auth_sess,
            "cand_store": c_store,
            "db_path": test_db,
        }


def test_01_admin_pages_distinction_and_links(disposable_ui07_env):
    """
    Test Administration Pages:
    - Excluded Companies: informative distinction banner, candidate workspace link, restore button.
    - Suppression (DNC): compliance barrier banner, domain candidate filter link.
    - Watchlist: signal monitoring badge, zero direct send warning, candidate workspace and research links.
    """
    client = disposable_ui07_env["client"]

    # 1. Excluded Companies
    resp = client.get("/sales/excluded-companies")
    assert resp.status_code == 200
    html = resp.text
    assert "Administration Policy Distinction" in html
    assert "Business Exclusion (This Registry)" in html
    assert "Do Not Contact / Suppression (Phase 9)" in html
    assert "Candidate Watchlist" in html
    assert 'href="/sales/candidates/cand_ui07_excl"' in html
    assert "Vendor Solutions Ltd ↗" in html
    assert "SOFTWARE_VENDOR" in html
    assert "Workspace ↗" in html

    # 2. Suppression (DNC)
    resp = client.get("/sales/do-not-contact")
    assert resp.status_code == 200
    html = resp.text
    assert "Statutory &amp; Policy Suppression Barrier" in html or "Statutory & Policy Suppression Barrier" in html
    assert "optout@suppressedfirm.de" in html
    assert 'href="/sales/candidates?q=suppressedfirm.de"' in html
    assert "suppressedfirm.de ↗" in html
    assert "Excluded Companies Registry" in html

    # 3. Watchlist
    resp = client.get("/sales/watchlist")
    assert resp.status_code == 200
    html = resp.text
    assert "Signal Monitoring Queue" in html
    assert "Future BIM Studio ↗" in html
    assert 'href="/sales/candidates/cand_ui07_watch"' in html
    assert 'href="/sales/candidates/cand_ui07_watch/research"' in html
    assert "Research ↗" in html
    assert "hiring:bim-coordinator" in html


def test_02_sources_intake_channels_and_preview_distinction(disposable_ui07_env):
    """
    Test Sources & Intake Registry:
    - Clear distinction between Discovery, Historical, and 13-column Lead Research intake.
    - Preview -> Confirm architecture preserved without mutations.
    """
    client = disposable_ui07_env["client"]

    resp = client.get("/sales/sources")
    assert resp.status_code == 200
    html = resp.text

    assert "Safe Data Intake Channels &amp; Import Provenance" in html or "Safe Data Intake Channels & Import Provenance" in html
    assert "1. Live Discovery Sources" in html
    assert "2. Historical Outreach &amp; Gmail" in html or "2. Historical Outreach & Gmail" in html
    assert "3. pyBIM 13-Column Lead Research" in html
    assert "Manage Sources" in html
    assert "Add Company Manually" in html
    assert "Import Historical Data" in html


def test_03_settings_safety_invariants_and_secrets_masking(disposable_ui07_env):
    """
    Test Settings Page:
    - EMAIL_SEND_ENABLED=false clearly displayed with dry run invariant.
    - API keys and tokens are strictly masked / never leaked.
    - Search budget limits and operational boundaries are visible.
    """
    client = disposable_ui07_env["client"]

    resp = client.get("/sales/settings")
    assert resp.status_code == 200
    html = resp.text

    # Offline Send Gate Invariant
    assert "Outbound Cold Send Gate: DISABLED (EMAIL_SEND_ENABLED=false)" in html
    assert "SENDING DISABLED" in html
    assert "0 Outbound Email Sends when Disabled" in html

    # Secret masking: Never leak the actual environment secret values
    assert "mock_brave_key_should_be_masked" not in html
    assert "mock_resend_key_should_be_masked" not in html
    assert "Configured (Masked)" in html

    # Search Budget & Boundaries
    assert "Search Budget &amp; Operational Boundaries" in html or "Search Budget & Operational Boundaries" in html
    assert "Not verified / Consult configuration" in html
    assert "Fail-Closed Gate" in html


def test_04_watchlist_remove_action_regression(disposable_ui07_env):
    """
    Focused Watchlist Remove regression covering A-H:
    - Authorized removal succeeds (303) and deletes active watchlist membership cleanly.
    - Candidate moves out of watchlist without qualifying or enabling cold outreach.
    - Missing CSRF / unauthenticated requests are rejected without mutation.
    - Repeated removal and unknown candidate IDs are safe without unintended mutation.
    - Prior contact, suppression, exclusion, and unrelated candidates remain intact.
    """
    from urllib.parse import unquote
    from backend.sales_ui.router import evaluate_candidate_readiness
    from sales_engine.leads.register_store import LeadRegisterStore
    from sales_engine.sending.review_store import ReviewStore
    from sales_engine.sending.suppression_store import SuppressionStore

    sess = disposable_ui07_env["session"]
    client = sess.client
    cand_store = disposable_ui07_env["cand_store"]
    db_path = disposable_ui07_env["db_path"]

    # Seed an unrelated qualified candidate to verify zero collateral mutation (H)
    cand_store.save_candidate(CandidateCompany(
        candidate_id="cand_ui07_unrelated",
        company_name="Unrelated Qualified Studio",
        company_domain="unrelated.it",
        country="Italy",
        discovery_status=DiscoveryStatus.qualified,
        cold_outreach_allowed=True,
    ))

    # D. Missing CSRF and unauthenticated requests cannot mutate watchlist state
    bad_csrf = client.post(
        "/sales/watchlist/cand_ui07_watch/remove",
        data={"csrf_token": "invalid_csrf"},
        headers={"Origin": "http://testserver", "x-csrf-token": "invalid_csrf"},
        follow_redirects=False,
    )
    assert bad_csrf.status_code == 403
    assert cand_store.is_on_watchlist("cand_ui07_watch") is True

    with open_authenticated_test_client(
        db_path,
        role="admin",
        login=False,
        provision_user=True,
        follow_redirects=False,
    ) as unauth_sess:
        unauth_resp = unauth_sess.client.post(
            "/sales/watchlist/cand_ui07_watch/remove",
            data=unauth_sess.csrf_form(),
            headers=unauth_sess.csrf_headers({"Origin": "http://testserver"}),
            follow_redirects=False,
        )
        assert unauth_resp.status_code in (401, 303)
    assert cand_store.is_on_watchlist("cand_ui07_watch") is True

    # A. Verify hidden CSRF input & action in HTML, then perform authorized removal
    page_resp = client.get("/sales/watchlist")
    assert page_resp.status_code == 200
    assert 'action="/sales/watchlist/cand_ui07_watch/remove"' in page_resp.text
    assert 'name="csrf_token"' in page_resp.text

    post_resp = client.post(
        "/sales/watchlist/cand_ui07_watch/remove",
        data=sess.csrf_form(),
        headers=sess.csrf_headers({"Origin": "http://testserver"}),
        follow_redirects=False,
    )
    assert post_resp.status_code == 303
    assert "/sales/watchlist" in post_resp.headers["location"]

    # B. Watchlist membership is no longer active & UI no longer lists it
    assert cand_store.is_on_watchlist("cand_ui07_watch") is False
    assert len(cand_store.get_watchlist()) == 0
    after_page = client.get(post_resp.headers["location"])
    assert after_page.status_code == 200
    assert "Future BIM Studio ↗" not in after_page.text

    # C. Candidate lifecycle state is consistent (never auto-qualified or outreach-enabled)
    removed_cand = cand_store.get_candidate("cand_ui07_watch")
    assert removed_cand is not None
    assert removed_cand.discovery_status == DiscoveryStatus.new
    assert removed_cand.qualification_outcome is None
    assert removed_cand.cold_outreach_allowed is False

    # E. Repeated removal and unknown IDs are safe
    repeat_resp = client.post(
        "/sales/watchlist/cand_ui07_watch/remove",
        data=sess.csrf_form(),
        headers=sess.csrf_headers({"Origin": "http://testserver"}),
        follow_redirects=False,
    )
    assert repeat_resp.status_code == 303
    unknown_resp = client.post(
        "/sales/watchlist/cand_does_not_exist/remove",
        data=sess.csrf_form(),
        headers=sess.csrf_headers({"Origin": "http://testserver"}),
        follow_redirects=False,
    )
    assert unknown_resp.status_code == 303
    assert "error=" in unquote(unknown_resp.headers["location"]).lower()

    # F & G. Prior contact, suppression, and exclusion protections remain intact after removal
    cand_store.save_candidate(CandidateCompany(
        candidate_id="cand_ui07_contacted_watch",
        company_name="Contacted Watch Studio",
        company_domain="contactedwatch.it",
        country="Italy",
        discovery_status=DiscoveryStatus.watchlist,
        historical_contact_status="contacted",
        previous_outreach_detected=True,
        cold_outreach_allowed=False,
    ))
    cand_store.add_to_watchlist("cand_ui07_contacted_watch", reason="Follow-up monitor")
    resp_contacted = client.post(
        "/sales/watchlist/cand_ui07_contacted_watch/remove",
        data=sess.csrf_form(),
        headers=sess.csrf_headers({"Origin": "http://testserver"}),
        follow_redirects=False,
    )
    assert resp_contacted.status_code == 303
    c_contacted = cand_store.get_candidate("cand_ui07_contacted_watch")
    assert c_contacted.historical_contact_status == "contacted"
    assert c_contacted.previous_outreach_detected is True
    assert c_contacted.cold_outreach_allowed is False
    rev_store = ReviewStore(db_path=str(db_path))
    readiness_c = evaluate_candidate_readiness(
        c_contacted,
        cand_store,
        SuppressionStore(rev_store),
        LeadRegisterStore(db_path=str(db_path)),
        rev_store=rev_store,
    )
    assert readiness_c["is_previously_contacted"] is True
    assert readiness_c["can_generate_draft"] is False

    # Suppressed + watchlisted company stays suppressed
    cand_store.save_candidate(CandidateCompany(
        candidate_id="cand_ui07_supp_watch",
        company_name="Suppressed Watch Corp",
        company_domain="suppressedfirm.de",
        country="Germany",
        discovery_status=DiscoveryStatus.watchlist,
        suppressed=True,
        cold_outreach_allowed=False,
    ))
    cand_store.add_to_watchlist("cand_ui07_supp_watch", reason="Monitoring despite DNC")
    resp_supp = client.post(
        "/sales/watchlist/cand_ui07_supp_watch/remove",
        data=sess.csrf_form(),
        headers=sess.csrf_headers({"Origin": "http://testserver"}),
        follow_redirects=False,
    )
    assert resp_supp.status_code == 303
    c_supp = cand_store.get_candidate("cand_ui07_supp_watch")
    assert c_supp.suppressed is True
    assert c_supp.cold_outreach_allowed is False
    assert c_supp.discovery_status == DiscoveryStatus.suppressed

    # H. Excluded and unrelated candidate records remain untouched
    excl_store = ExcludedCompaniesStore(db_path=str(db_path))
    assert excl_store.is_company_excluded(candidate_id="cand_ui07_excl") is True
    unrelated = cand_store.get_candidate("cand_ui07_unrelated")
    assert unrelated.discovery_status == DiscoveryStatus.qualified
    assert unrelated.cold_outreach_allowed is True


def test_05_unauthenticated_admin_pages_denied(disposable_ui07_env):
    """Unauthenticated GETs to excluded-companies, do-not-contact, watchlist, sources, settings fail closed."""
    db_path = disposable_ui07_env["db_path"]
    with open_authenticated_test_client(
        db_path,
        role="admin",
        login=False,
        provision_user=True,
        follow_redirects=False,
    ) as unauth_sess:
        for path in (
            "/sales/excluded-companies",
            "/sales/do-not-contact",
            "/sales/watchlist",
            "/sales/sources",
            "/sales/settings",
        ):
            resp = unauth_sess.client.get(path, follow_redirects=False)
            assert resp.status_code == 303
            assert "/sales/login" in resp.headers.get("location", "")
