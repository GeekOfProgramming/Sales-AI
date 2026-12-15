"""
tests/test_research_commits_traceability_02e.py
PHASE-02E: Focused synthetic QA for Research Commits, Evidence/Cost Traceability,
Legacy Compatibility, Credential Redaction, and Read-Only History UI (+ Playwright fixture check).

Zero live APIs, zero operational DBs, zero real crawling.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany, CompanyTier
from sales_engine.leads.register_models import FieldReviewRecord, LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.research.company_analysis_service import execute_company_analysis
from sales_engine.research.intelligent_page_selector import RESEARCH_13_FIELDS
from sales_engine.research.research_budget import ResearchBudgetStore
from sales_engine.research.research_commits import build_research_commits_history, redact_credentials
from sales_engine.research.research_store import (
    CompanyAnalysisRecord,
    PageEvidence,
    ResearchSnapshotStore,
)
from tests.support.authenticated_client import open_authenticated_test_client


def _seed_candidate(db_path: Path, cid: str, domain: str, name: str):
    cand_store = CandidateStore(db_path=str(db_path))
    reg_store = LeadRegisterStore(db_path=str(db_path))
    snap_store = ResearchSnapshotStore(db_path=db_path)

    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name=name,
            company_domain=domain,
            country="Italy",
            company_tier=CompanyTier.tier_1,
            discovery_status="qualified",
            qualification_outcome="qualified_for_enrichment",
            manual_review_decision="APPROVED",
            research_status="completed",
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            record_number=202,
            company_name=name,
            official_website=f"https://{domain}",
            business_activities="BIM & Structural Engineering",
            verification_status="Needs Review",
        )
    )
    return cand_store, reg_store, snap_store


def _make_two_page_snapshot(snap_store: ResearchSnapshotStore, cid: str, sid: str, domain: str):
    p1 = PageEvidence(
        snapshot_id=sid,
        evidence_id="EV_01",
        requested_url=f"https://{domain}/services",
        resolved_url=f"https://{domain}/services",
        page_type="SERVICES",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-14T10:00:00Z",
        title="Servizi BIM",
        meta_description="Servizi di progettazione BIM",
        content_sha256="sha_ev1",
        cleaned_text="Offriamo servizi di coordinamento BIM, modellazione Revit e progettazione MEP in Italia.",
        body_content_sha256="sha_ev1",
        extraction_quality_status="CONTENT_VALID",
    )
    p2 = PageEvidence(
        snapshot_id=sid,
        evidence_id="EV_02",
        requested_url=f"https://{domain}/about",
        resolved_url=f"https://{domain}/about",
        page_type="ABOUT_COMPANY",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-14T10:00:01Z",
        title="Chi Siamo",
        meta_description="Studio di ingegneria",
        content_sha256="sha_ev2",
        cleaned_text="Studio tecnico fondato nel 2005 con sede a Milano.",
        body_content_sha256="sha_ev2",
        extraction_quality_status="CONTENT_VALID",
    )
    return snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain=domain,
        company_name="Traceability Firm Srl",
        pages=[p1, p2],
        snapshot_id=sid,
    )


def test_research_commit_dispatched_vs_planned_retries_and_redaction(tmp_path: Path):
    db_path = tmp_path / "commits_core.db"
    cid = "cand:domain:trace-firm.it"
    other_cid = "cand:domain:other-firm.it"
    _, reg_store, snap_store = _seed_candidate(db_path, cid, "trace-firm.it", "Traceability Firm Srl")
    from sales_engine.llm_gateway.provider_governance import ProviderAccountStore
    ProviderAccountStore(snap_store.db_path).save_config(
        provider_id="gemini",
        account_tier="PAID",
        usage_policy="PAID_AUTHORIZED",
        entitlement_verified=True,
        quota_rpm=60,
        quota_tpm=1_000_000,
        quota_rpd=1500,
        is_draft=False,
        actor_id="qa_synthetic",
    )
    _seed_candidate(db_path, other_cid, "other-firm.it", "Other Firm Srl")

    # Preserve operator-approved field
    reg_store.save_field_review(
        FieldReviewRecord(
            candidate_id=cid,
            field_name="business_activities",
            approved_value="BIM Structural",
            value_checksum="chk_struct",
            review_state="OPERATOR_APPROVED",
            source_type="operator_manual",
        )
    )

    snap = _make_two_page_snapshot(snap_store, cid, "snap_trace_1", "trace-firm.it")
    reg_rec = reg_store.get_record(cid)

    class _FakeResp:
        def __init__(self):
            self.ok = True
            self.status = "SUCCESS"
            payload = {
                f: {
                    "value": "BIM & MEP" if "activities" in f else "Traceability Firm Srl",
                    "source_url": "https://trace-firm.it/services",
                    "confidence": 0.9,
                    "is_hypothesis": False,
                }
                for f in RESEARCH_13_FIELDS
            }
            self.content = json.dumps(payload)
            self.parsed_json = payload
            self.input_tokens = 250
            self.output_tokens = 120
            self.estimated_cost_usd = 0.0015
            self.actual_cost_usd = 0.0015
            self.provider_id = "gemini"
            self.provider_name = "gemini"
            self.model = "gemini-2.5-flash-lite"
            self.model_id = "gemini-2.5-flash-lite"
            self.raw_response = {}
            self.error_code = None
            self.error_message = None
            self.finish_reason = "stop"
            self.usage_certainty = "confirmed"

    class _FakeGW:
        def generate(self, *a, **kw):
            return _FakeResp()

    res = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        provider_id="gemini",
        model="gemini-2.5-flash-lite",
        snapshot_store=snap_store,
        gateway_override=_FakeGW(),
        reg_record=reg_rec,
        research_mode="FULL_RESEARCH",
        operator_id="qa_operator",
    )
    assert res.status == "SUCCESS"
    assert res.research_commit_id == f"rc_{res.analysis_id}"
    assert "EV_01" in res.dispatched_evidence_ids

    # Inject a simulated failed retry attempt and secret-bearing diagnostic string
    with snap_store._get_connection() as conn:
        conn.execute(
            """
            INSERT INTO analysis_chunk_attempts
            (attempt_id, chunk_record_id, analysis_id, candidate_id, snapshot_id, snapshot_checksum,
             chunk_index, total_chunks, chunk_hash, provider, model, schema_version, prompt_version,
             status, created_at, completed_at, proposed_fields_json, error_message)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "att_retry_1", f"chk_{res.analysis_id}_1", res.analysis_id, cid, snap.snapshot_id,
                snap.content_checksum, 1, 1, "h1", "gemini", "gemini-2.5-flash-lite", "1.0", "1.0",
                "FAILED", "2026-12-14T10:00:02Z", "2026-12-14T10:00:03Z", "{}",
                "HTTP 503 with Authorization: Bearer secret_tok_999 and AIzaSyFakeKey123456789012345",
            ),
        )
        # Add an un-dispatched planned record for other_cid to verify candidate isolation
        conn.execute(
            """
            INSERT INTO company_analysis_records
            (analysis_id, candidate_id, snapshot_id, provider, model, created_at, status, proposed_fields_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("an_other", other_cid, snap.snapshot_id, "groq", "llama-3.3-70b", "2026-12-14T10:05:00Z", "SUCCESS", "{}"),
        )
        conn.commit()

    budget_store = ResearchBudgetStore(db_path=db_path)
    hist = build_research_commits_history(candidate_id=cid, snap_store=snap_store, budget_store=budget_store)

    assert hist["total_count"] == 1
    c0 = hist["commits"][0]
    assert c0["candidate_id"] == cid
    assert c0["is_legacy_incomplete"] is False
    assert c0["dispatch_verified"] is True
    assert any(ev["evidence_id"] == "EV_01" and "coordinamento BIM" in ev["excerpt"] for ev in c0["dispatched_evidence"])
    assert len(c0["attempts"]) >= 1
    assert "secret_tok_999" not in json.dumps(c0)
    assert "AIzaSyFakeKey123456789012345" not in json.dumps(c0)
    assert "[REDACTED]" in (c0["attempts"][0]["error_message"] or "")
    # Approved field untouched
    assert reg_store.get_field_reviews(cid)["business_activities"].approved_value == "BIM Structural"


def test_legacy_compatibility_unknown_billing_and_no_double_counting(tmp_path: Path):
    db_path = tmp_path / "commits_legacy.db"
    cid = "cand:domain:legacy-firm.it"
    _, _, snap_store = _seed_candidate(db_path, cid, "legacy-firm.it", "Legacy Firm Srl")
    snap = _make_two_page_snapshot(snap_store, cid, "snap_leg", "legacy-firm.it")
    budget_store = ResearchBudgetStore(db_path=db_path)
    cycle = budget_store.get_or_create_active_cycle(cid, operator_id="operator")

    # Save a legacy record (missing research_commit_id, pricing_version, dispatched_evidence_ids)
    legacy_rec = CompanyAnalysisRecord(
        analysis_id="an_legacy_01",
        candidate_id=cid,
        snapshot_id=snap.snapshot_id,
        provider="gemini",
        model="gemini-2.0-flash",
        created_at="2026-06-01T12:00:00Z",
        status="SUCCESS",
        proposed_fields={},
        input_tokens=None,
        output_tokens=None,
        cost_estimate=None,
    )
    snap_store.save_analysis_record(legacy_rec)

    # Save a second multi-provider commit with UNCERTAIN reservation (billing must stay UNKNOWN)
    uncertain_rec = CompanyAnalysisRecord(
        analysis_id="an_groq_02",
        candidate_id=cid,
        snapshot_id=snap.snapshot_id,
        provider="groq",
        model="llama-3.3-70b-versatile",
        created_at="2026-12-14T11:00:00Z",
        status="FAILED",
        proposed_fields={},
        input_tokens=None,
        output_tokens=None,
        cost_estimate=0.0042,
        cycle_id=cycle.cycle_id,
        research_commit_id="rc_an_groq_02",
        research_mode="MISSING_FIELDS",
        pricing_version="2026-12-01.v1",
    )
    snap_store.save_analysis_record(uncertain_rec)

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO research_attempt_reservations
            (reservation_id, attempt_key, cycle_id, analysis_id, candidate_id, snapshot_id,
             chunk_index, chunk_hash, attempt_number, provider, model, estimated_max_micro_usd,
             confirmed_micro_usd, status, usage_certainty, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "res_unc_1", "k_unc_1", cycle.cycle_id, "an_groq_02", cid, snap.snapshot_id,
                1, "ch1", 1, "groq", "llama-3.3-70b-versatile", 4200, None, "UNCERTAIN", "UNCERTAIN",
                "2026-12-14T11:00:00Z",
            ),
        )
        conn.commit()

    hist = build_research_commits_history(candidate_id=cid, snap_store=snap_store, budget_store=budget_store)
    assert hist["total_count"] == 2

    # Filter by provider=groq
    hist_groq = build_research_commits_history(
        candidate_id=cid, snap_store=snap_store, budget_store=budget_store, provider_filter="groq"
    )
    assert hist_groq["filtered_count"] == 1
    g = hist_groq["commits"][0]
    assert g["tokens_and_costs"]["actual_billed_cost_usd"] == "UNKNOWN"
    assert g["tokens_and_costs"]["uncertain_exposure_micro_usd"] == 4200
    assert g["tokens_and_costs"]["paid_equivalent_cost_usd"] == 0.0042  # preserved historical estimate
    assert g["pricing_version"] == "2026-12-01.v1"

    # Legacy record
    leg = [c for c in hist["commits"] if c["analysis_id"] == "an_legacy_01"][0]
    assert leg["is_legacy_incomplete"] is True
    assert leg["dispatch_verified"] is False
    assert leg["dispatched_evidence"] == []
    assert leg["tokens_and_costs"]["confirmed_input_tokens"] == "UNKNOWN"
    assert leg["tokens_and_costs"]["actual_billed_cost_usd"] == "UNKNOWN"


def test_readonly_history_ui_and_playwright_chromium_fixture(tmp_path: Path):
    db_file = tmp_path / "ui_history.db"
    cid = "cand:domain:hist-ui.it"

    with open_authenticated_test_client(db_file, role="operator") as sess:
        _, reg_store, _ = _seed_candidate(db_file, cid, "hist-ui.it", "History UI Firm Srl")
        snap_store = ResearchSnapshotStore()
        snap = _make_two_page_snapshot(snap_store, cid, "snap_hist_ui", "hist-ui.it")
        snap_store.save_analysis_record(
            CompanyAnalysisRecord(
                analysis_id="an_ui_1",
                candidate_id=cid,
                snapshot_id=snap.snapshot_id,
                provider="gemini",
                model="gemini-2.5-flash-lite",
                created_at="2026-12-14T12:00:00Z",
                status="SUCCESS",
                proposed_fields={},
                input_tokens=150,
                output_tokens=60,
                cost_estimate=0.0008,
                research_commit_id="rc_an_ui_1",
                research_mode="FULL_RESEARCH",
                transport="openai_compat",
                pricing_version="2026-12-01.v1",
                dispatched_evidence_ids=["EV_01"],
                dispatched_urls=["https://hist-ui.it/services"],
            )
        )

        resp = sess.client.get(f"/sales/candidates/{cid}/research")
        assert resp.status_code == 200
        assert "research-commits-history" in resp.text
        assert "rc_an_ui_1" in resp.text
        assert "https://hist-ui.it/services" in resp.text

        # Verify GET filter works and remains read-only
        resp_filt = sess.client.get(f"/sales/candidates/{cid}/research?commit_provider=groq")
        assert resp_filt.status_code == 200
        assert "No Research Commits recorded" in resp_filt.text

        # Playwright Chromium isolated local fixture check on rendered HTML
        from playwright.sync_api import sync_playwright

        html_fixture = tmp_path / "history_rendered.html"
        html_fixture.write_text(resp.text, encoding="utf-8")
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            page.goto(html_fixture.as_uri())
            assert page.locator("#research-commits-history").is_visible()
            assert "rc_an_ui_1" in page.locator("#research-commits-history").inner_text()
            browser.close()
