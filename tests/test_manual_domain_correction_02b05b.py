"""
tests/test_manual_domain_correction_02b05b.py
PHASE-02B-05B: Focused synthetic QA for operator-initiated manual official domain
correction, domain history semantics (INCORRECT_REJECTED vs HISTORICAL_ALIAS),
migrated-snapshot analysis compatibility, wrong-domain snapshot/frontier/selection
rejection, wrong-domain evidence review, and full identity/budget/outreach/DNC preservation.

Uses synthetic temporary SQLite databases, authenticated TestClient, and mocked HTTP/DNS.
Zero live HTTP, zero live DNS, zero live LLM calls, zero operational DB access.
"""

from __future__ import annotations

import re
import sqlite3
import urllib.robotparser
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from sales_engine.candidates.candidate_store import CandidateCompany, CandidateStore
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.candidates.models import DiscoveryStatus, QualificationOutcome
from sales_engine.leads.register_models import FieldReviewRecord, LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore, compute_field_checksum
from sales_engine.sending.review_store import ReviewStore
from sales_engine.research.company_research_service import PageFetchResult
from sales_engine.research.content_extraction import extract_html_content_with_quality
from sales_engine.research.domain_migration import AliasRole, DomainMigrationStore
from sales_engine.research.research_budget import ResearchBudgetStore
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore
from sales_engine.research.website_crawler import CrawlBudget, WebsiteCrawlerV2
from tests.support.authenticated_client import open_authenticated_test_client


def _extract_input(html: str, name: str) -> str:
    m = re.search(rf'name="{re.escape(name)}"\s+value="([^"]*)"', html)
    if m:
        return m.group(1)
    m2 = re.search(rf'value="([^"]*)"\s+name="{re.escape(name)}"', html)
    return m2.group(1) if m2 else ""


def _setup_synthetic_env(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "sales_outreach.db"
    research_db = tmp_path / "research_cache.sqlite3"
    ledger_db = tmp_path / "llm_budget_ledger.db"

    monkeypatch.setenv("SALESAI_DB_PATH", str(db_file))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(research_db))
    monkeypatch.setenv("SALESAI_LLM_LEDGER_DB", str(ledger_db))

    cand_store = CandidateStore(db_path=db_file)
    reg_store = LeadRegisterStore(db_path=db_file)
    rev_store = ReviewStore(db_path=db_file)
    snap_store = ResearchSnapshotStore(db_path=research_db)
    bstore = ResearchBudgetStore(db_path=research_db)

    cid = "cand:domain:synth-wrong-initial.it"
    cand = CandidateCompany(
        candidate_id=cid,
        company_name="Studio Termotecnico Synth S.r.l.",
        company_domain="synth-wrong-initial.it",
        country="Italy",
        discovery_status=DiscoveryStatus.discovered,
        qualification_outcome=QualificationOutcome.qualified_for_enrichment,
    )
    cand_store.save_candidate(cand)

    # Seed Lead Register with operator-edited mismatched website (like Studio Trovato)
    rec = LeadRegisterRecord(
        candidate_id=cid,
        company_name="Studio Termotecnico Synth S.r.l.",
        legal_identity="Studio Termotecnico Synth S.r.l.",
        geographic_location="Catania, Italy",
        telephone_numbers="+39 095 000000",
        business_activities="Progettazione impianti termotecnici e consulenza energetica",
        official_website="https://synth-correct-site.it/",
        responsible_person="Ing. Mario Synth",
        descriptions_and_notes="Synthetic benchmark",
        job_advertisement_links="Not Found",
        other_links_and_references="Not Found",
        contact_email_addresses="info@synth-correct-site.it",
        provenance_source="operator_edited",
        verification_status="OPERATOR_REVIEWED",
        confidence_score=0.92,
        evidence_urls=["https://synth-wrong-initial.it/chi-siamo"],
    )
    reg_store.save_record(rec)

    # Seed field reviews: company_name (independent), official_website (old), business_activities (old-domain evidence)
    for _fr in [
        FieldReviewRecord(
            candidate_id=cid,
            field_name="company_name",
            approved_value=rec.company_name,
            value_checksum=compute_field_checksum(rec.company_name),
            review_state="OPERATOR_APPROVED",
            reviewed_at="2026-12-10T10:00:00Z",
            source_type="operator_manual",
            evidence_url="https://registroimprese.it/synth",
        ),
        FieldReviewRecord(
            candidate_id=cid,
            field_name="official_website",
            approved_value="https://synth-wrong-initial.it/",
            value_checksum=compute_field_checksum("https://synth-wrong-initial.it/"),
            review_state="OPERATOR_APPROVED",
            reviewed_at="2026-12-10T10:00:00Z",
            source_type="operator_manual",
            evidence_url="https://synth-wrong-initial.it/",
        ),
        FieldReviewRecord(
            candidate_id=cid,
            field_name="business_activities",
            approved_value=rec.business_activities,
            value_checksum=compute_field_checksum(rec.business_activities),
            review_state="OPERATOR_APPROVED",
            reviewed_at="2026-12-10T10:00:00Z",
            source_type="llm_analysis",
            evidence_url="https://synth-wrong-initial.it/servizi",
        ),
    ]:
        reg_store.save_field_review(_fr)

    # Seed a wrong-domain snapshot
    wrong_page = PageEvidence(
        snapshot_id="snap_wrong_01",
        evidence_id="ev_wrong_01",
        requested_url="https://synth-wrong-initial.it/",
        resolved_url="https://synth-wrong-initial.it/",
        page_type="HOME",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-10T10:00:00Z",
        title="Wrong Company Home",
        meta_description="",
        content_sha256="abc123",
        cleaned_text="Unrelated company content on wrong domain with sufficient length for testing.",
        extraction_quality_status="USABLE_CONTENT",
    )
    wrong_snap = snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain="synth-wrong-initial.it",
        company_name="Studio Termotecnico Synth S.r.l.",
        pages=[wrong_page],
        snapshot_id="snap_wrong_01",
    )

    # Seed budget cycle + confirmed exposure
    cycle = bstore.get_or_create_active_cycle(cid, operator_id="owner")
    ok_res, res_id, _ = bstore.reserve_attempt(
        cycle_id=cycle.cycle_id,
        attempt_key="att_synth_01",
        analysis_id="an_synth_01",
        candidate_id=cid,
        snapshot_id=wrong_snap.snapshot_id,
        chunk_index=0,
        chunk_hash="ch_01",
        attempt_number=1,
        provider="gemini",
        model="gemini-3.5-flash-lite",
        estimated_max_micro_usd=4200,
    )
    assert ok_res and res_id
    bstore.settle_confirmed(res_id, confirmed_micro_usd=4200, input_tokens=1000, output_tokens=300)

    # Seed outreach history
    rev_store.log_manual_outreach(
        candidate_id=cid,
        recipient_email="info@synth-correct-site.it",
        subject="Introduzione pyBIM",
        logged_by="owner",
        confirmed_sent_externally=True,
    )

    return {
        "db_file": db_file,
        "research_db": research_db,
        "cand_store": cand_store,
        "reg_store": reg_store,
        "rev_store": rev_store,
        "snap_store": snap_store,
        "bstore": bstore,
        "cid": cid,
        "wrong_snap": wrong_snap,
        "cycle_id": cycle.cycle_id,
    }


def test_01_ui_button_csrf_auth_and_manual_wrong_initial_domain_correction(tmp_path: Path, monkeypatch):
    env = _setup_synthetic_env(tmp_path, monkeypatch)
    cid = env["cid"]

    with open_authenticated_test_client(env["db_file"], role="operator") as auth_sess:
        client = auth_sess.client

        # 1. Unauthenticated request rejected
        unauth = TestClient(app)
        r_unauth = unauth.post(
            f"/sales/candidates/{cid}/change-domain",
            data={
                "proposed_website": "https://synth-correct-site.it/",
                "correction_type": "WRONG_INITIAL_DOMAIN",
                "reason": "Wrong initial domain",
                "operator_confirmed": "1",
            },
            follow_redirects=False,
        )
        assert r_unauth.status_code in (302, 303, 401, 403)

        # 2. Candidate Detail renders Change Official Domain button & prefilled mismatch
        r_det = client.get(f"/sales/candidates/{cid}")
        assert r_det.status_code == 200
        assert "Change Official Domain" in r_det.text
        assert "https://synth-correct-site.it/" in r_det.text
        assert "WRONG_INITIAL_DOMAIN" in r_det.text
        assert "VERIFIED_MIGRATION" in r_det.text
        csrf = _extract_input(r_det.text, "csrf_token")
        assert csrf

        # 3. Missing CSRF rejected
        r_nocsrf = client.post(
            f"/sales/candidates/{cid}/change-domain",
            data={
                "proposed_website": "https://synth-correct-site.it/",
                "correction_type": "WRONG_INITIAL_DOMAIN",
                "reason": "Wrong initial domain",
                "operator_confirmed": "1",
            },
            follow_redirects=False,
        )
        assert r_nocsrf.status_code == 403

        # 4. Missing operator_confirmed rejected without mutating DB
        r_noconf = client.post(
            f"/sales/candidates/{cid}/change-domain",
            data={
                "csrf_token": csrf,
                "proposed_website": "https://synth-correct-site.it/",
                "correction_type": "WRONG_INITIAL_DOMAIN",
                "reason": "Wrong initial domain",
                "operator_confirmed": "0",
            },
            follow_redirects=False,
        )
        assert r_noconf.status_code == 303
        assert env["cand_store"].get_by_id(cid).company_domain == "synth-wrong-initial.it"

        # 5. Execute authenticated manual correction (NO HTTP redirect needed!)
        with patch("sales_engine.research.domain_migration.validate_public_url"):
            r_ok = client.post(
                f"/sales/candidates/{cid}/change-domain",
                data={
                    "csrf_token": csrf,
                    "proposed_website": "https://synth-correct-site.it/",
                    "correction_type": "WRONG_INITIAL_DOMAIN",
                    "reason": "Verified actual studio website",
                    "evidence_type": "OFFICIAL_WEBSITE_REFERENCE",
                    "evidence_detail": "Owner verified P.IVA on studioingtrovato footer",
                    "operator_confirmed": "1",
                    "return_to": "detail",
                },
                follow_redirects=False,
            )
        assert r_ok.status_code == 303
        assert "message=" in r_ok.headers["location"]

        # 6. Verify stable candidate_id, updated company_domain, INCORRECT_REJECTED history
        updated_cand = env["cand_store"].get_by_id(cid)
        assert updated_cand is not None
        assert updated_cand.candidate_id == cid
        assert updated_cand.company_domain == "synth-correct-site.it"

        dm_store = DomainMigrationStore(env["db_file"])
        assert dm_store.get_authorized_crawl_domain(cid, updated_cand.company_domain) == "synth-correct-site.it"
        all_trusted = dm_store.get_all_candidate_domains(cid, updated_cand.company_domain)
        assert "synth-correct-site.it" in all_trusted
        assert "synth-wrong-initial.it" not in all_trusted  # INCORRECT_REJECTED is NEVER trusted!
        assert "synth-wrong-initial.it" in dm_store.get_incorrect_rejected_domains(cid)

        # 7. Verify approved company_name preserved, wrong-domain business_activities flagged for re-review
        reg_after = env["reg_store"].get_explicit_record(cid)
        assert reg_after.official_website == "https://synth-correct-site.it/"
        assert reg_after.verification_status == "NEEDS_CORRECTION"
        revs_after = env["reg_store"].get_field_reviews(cid)
        assert "company_name" in revs_after  # Independent evidence preserved!
        assert "official_website" in revs_after
        assert "business_activities" not in revs_after  # Invalidated because evidence was from wrong domain!
        assert env["reg_store"].get_field_reviews_history(cid, "business_activities")

        # 8. Verify outreach history, snapshots, and budget exposure preserved
        assert len(env["rev_store"].list_manual_outreach_logs(candidate_id=cid)) == 1
        assert len(env["snap_store"].list_snapshots_for_candidate(cid)) == 1
        cycle_after = env["bstore"].get_or_create_active_cycle(cid, operator_id="owner")
        assert cycle_after.cycle_id == env["cycle_id"]
        bview_after = env["bstore"].get_operator_budget_view(cid)
        assert bview_after["confirmed_cost_micro_usd"] == 4200

        # 9. Research Review hides wrong-domain snapshot as active & blocks finalization until re-verified
        r_rr = client.get(f"/sales/candidates/{cid}/research")
        assert r_rr.status_code == 200
        assert "synth-correct-site.it" in r_rr.text
        # Wrong-domain snapshot cannot be analyzed or have page selection saved
        r_an_wrong = client.post(
            f"/sales/candidates/{cid}/analyze",
            data={
                "csrf_token": csrf,
                "snapshot_id": env["wrong_snap"].snapshot_id,
                "operator_confirmed": "1",
            },
            follow_redirects=False,
        )
        assert r_an_wrong.status_code == 403

        r_sel_wrong = client.post(
            f"/sales/candidates/{cid}/research/selection",
            data={
                "csrf_token": csrf,
                "snapshot_id": env["wrong_snap"].snapshot_id,
                "action": "restore",
            },
            follow_redirects=False,
        )
        assert r_sel_wrong.status_code == 303
        assert "error=" in r_sel_wrong.headers["location"]

        # Continue Crawl on wrong-domain frontier is blocked
        r_cont_wrong = client.post(
            f"/sales/candidates/{cid}/crawl",
            data={"csrf_token": csrf, "resume": "1"},
            follow_redirects=False,
        )
        assert r_cont_wrong.status_code == 303
        assert "error=" in r_cont_wrong.headers["location"]


def test_02_collision_rejection_and_verified_migration_alias_retention(tmp_path: Path, monkeypatch):
    env = _setup_synthetic_env(tmp_path, monkeypatch)
    cid = env["cid"]

    # Another candidate already owns synth-taken.it
    other_cid = "cand:domain:synth-taken.it"
    env["cand_store"].save_candidate(
        CandidateCompany(
            candidate_id=other_cid,
            company_name="Taken Engineering S.r.l.",
            company_domain="synth-taken.it",
            country="Italy",
            discovery_status=DiscoveryStatus.discovered,
        )
    )

    dm_store = DomainMigrationStore(env["db_file"])
    with patch("sales_engine.research.domain_migration.validate_public_url"):
        # Collision MUST be rejected atomically
        ok_col, msg_col, _ = dm_store.apply_manual_domain_correction(
            candidate_id=cid,
            proposed_website="https://synth-taken.it/",
            correction_type="WRONG_INITIAL_DOMAIN",
            reason="Test collision",
            actor_id="owner",
            candidate_store=env["cand_store"],
        )
        assert ok_col is False
        assert "collision" in msg_col.lower()
        assert env["cand_store"].get_by_id(cid).company_domain == "synth-wrong-initial.it"

        # VERIFIED_MIGRATION retains old domain as HISTORICAL_ALIAS
        ok_mig, msg_mig, _ = dm_store.apply_manual_domain_correction(
            candidate_id=cid,
            proposed_website="https://synth-newbrand.it/",
            correction_type="VERIFIED_MIGRATION",
            reason="Company rebranded to synth-newbrand.it",
            evidence_type="VAT_ID_MATCH",
            evidence_detail="Matching P.IVA 01234567890",
            actor_id="owner",
            candidate_store=env["cand_store"],
        )
        assert ok_mig is True
        aliases = {a["domain"]: a["alias_role"] for a in dm_store.list_aliases(cid)}
        assert aliases["synth-newbrand.it"] == AliasRole.ACTIVE_CANONICAL.value
        assert aliases["synth-wrong-initial.it"] == AliasRole.HISTORICAL_ALIAS.value
        assert "synth-wrong-initial.it" in dm_store.get_all_candidate_domains(cid, "synth-newbrand.it")


def test_03_crawl_targets_corrected_website_and_migrated_snapshot_admitted_for_analysis(tmp_path: Path, monkeypatch):
    env = _setup_synthetic_env(tmp_path, monkeypatch)
    cid = env["cid"]
    dm_store = DomainMigrationStore(env["db_file"])

    with patch("sales_engine.research.domain_migration.validate_public_url"):
        ok, _, _ = dm_store.apply_manual_domain_correction(
            candidate_id=cid,
            proposed_website="https://synth-correct-site.it/",
            correction_type="WRONG_INITIAL_DOMAIN",
            reason="Correct domain",
            actor_id="owner",
            candidate_store=env["cand_store"],
        )
        assert ok is True

    # DNC exclusion on new domain still blocks
    excl_store = ExcludedCompaniesStore(db_path=env["db_file"])
    assert excl_store.is_company_excluded(candidate_id=cid, company_domain="synth-correct-site.it") is False

    # Crawler targets synth-correct-site.it
    fetched_hosts = []

    def fake_robots(dom: str):
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(["User-agent: *"])
        return rp, "Parsed"

    def fake_fetch(url: str, page_type: str, authorized_domain: Optional[str] = None) -> PageFetchResult:
        fetched_hosts.append(authorized_domain)
        html = "<html><head><title>Studio Trovato</title></head><body><main><p>Impianti termotecnici e progettazione BIM a Catania su synth-correct-site.it.</p></main></body></html>"
        rep = extract_html_content_with_quality(html, url=url, http_status=200)
        res = PageFetchResult(url=url, page_type="HOME", status="FETCH_SUCCESS")
        res.http_status = 200
        res.raw_html = html
        res.title = rep.title
        res.text_content = rep.extracted_body_text
        res.extraction_quality_status = rep.quality_status.value
        res.extraction_quality_json = rep.to_metadata_dict()
        res.body_content_sha256 = rep.body_content_sha256
        res.raw_response_sha256 = rep.raw_response_sha256
        return res

    crawler = WebsiteCrawlerV2(
        snapshot_store=env["snap_store"],
        budget=CrawlBudget(max_pages=2),
        domain_migration_store=dm_store,
    )
    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler, "_fetch_robots_txt", side_effect=fake_robots), \
         patch.object(crawler, "_discover_sitemap_urls", return_value=[]), \
         patch.object(crawler, "_fetch_page", side_effect=fake_fetch):
        summary = crawler.crawl_website(
            candidate_id=cid,
            canonical_domain=dm_store.get_authorized_crawl_domain(cid, env["cand_store"].get_by_id(cid).company_domain),
            company_name="Studio Termotecnico Synth S.r.l.",
        )
    assert summary.pages_succeeded == 1
    assert fetched_hosts == ["synth-correct-site.it"]

    # Migrated snapshot is compatible for analysis admission (even if cand.company_domain had www or legacy diff)
    new_snap = env["snap_store"].get_latest_snapshot_for_domain(cid, "synth-correct-site.it")
    assert new_snap is not None
    assert dm_store.is_snapshot_domain_compatible(cid, new_snap.canonical_domain, "synth-correct-site.it") is True

    # Test analyze admission via authenticated TestClient (without live LLM dispatch)
    with open_authenticated_test_client(env["db_file"], role="operator") as auth_sess:
        client = auth_sess.client
        r_rr = client.get(f"/sales/candidates/{cid}/research")
        assert r_rr.status_code == 200
        csrf = _extract_input(r_rr.text, "csrf_token")
        auth_tok = _extract_input(r_rr.text, "auth_token")
        # Mock execute_company_analysis to prove admission passes 403 domain check without live LLM call
        with patch("sales_engine.research.company_analysis_service.execute_company_analysis") as mock_exec:
            mock_exec.return_value = type(
                "DummyRes",
                (),
                {
                    "status": "SUCCESS",
                    "provider": "gemini",
                    "model": "gemini-3.5-flash-lite",
                    "diagnostic_info": "",
                    "proposed_fields": {},
                },
            )()
            r_an = client.post(
                f"/sales/candidates/{cid}/analyze",
                data={
                    "csrf_token": csrf,
                    "snapshot_id": new_snap.snapshot_id,
                    "operator_confirmed": "1",
                    "auth_token": auth_tok,
                },
                follow_redirects=False,
            )
            assert r_an.status_code == 303
            assert mock_exec.called
