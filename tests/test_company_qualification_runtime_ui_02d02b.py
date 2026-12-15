"""
tests/test_company_qualification_runtime_ui_02d02b.py
PHASE-02D-02B: Focused synthetic QA for company qualification runtime and UI integration.

Zero live APIs, zero operational DBs, zero real crawling.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import pytest

from backend.schemas import ContactCandidate
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany, CompanyTier
from sales_engine.leads.register_models import FieldReviewRecord, LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.research.company_analysis_service import execute_company_analysis
from sales_engine.research.company_qualification import evaluate_and_persist_company_qualification
from sales_engine.research.domain_migration import DomainMigrationStore
from sales_engine.research.research_store import (
    PageEvidence,
    ResearchSnapshot,
    ResearchSnapshotStore,
)
from tests.support.authenticated_client import open_authenticated_test_client


class _FakeService:
    def __init__(self, sid: str, status: str):
        self.service_id = sid
        self.approved_status = status
        self.approval_decision = "withdrawn" if status == "withdrawn" else "approved"


class _FakeSnapshot:
    services = [
        _FakeService("S1-01", "user_confirmed_ready"),
        _FakeService("S2-01", "user_confirmed_conditional"),
        _FakeService("S3-01", "withdrawn"),
    ]


class _FakeKnowledgeSession:
    snapshot = _FakeSnapshot()
    current_approval_record = None

    def _effective_service_approval(self, svc):
        if svc.approved_status == "withdrawn":
            return "withdrawn", "withdrawn", "withdrawn", False
        return svc.approved_status, "approved", "approved", True

    def build_provenance(self, relevant_service_ids=None):
        from sales_engine.knowledge.context_coordinator import KnowledgeProvenanceEnvelope

        return KnowledgeProvenanceEnvelope(
            snapshot_id="kb_snap_02d02b",
            version_number=1,
            snapshot_checksum="chk_01",
            catalog_schema="pybim.service-catalog/2.5",
            approval_revision=1,
            freshness_status="fresh",
            frozen_at="2026-12-13T10:00:00Z",
            relevant_service_ids=list(relevant_service_ids or ["S1-01", "S2-01"]),
        )

    def get_qualification_contract(self):
        from sales_engine.knowledge.context_coordinator import QualificationKnowledgeContract

        return QualificationKnowledgeContract(
            implemented=True,
            provenance=self.build_provenance(),
            approved_strategy_weights={
                "bim_revit_digital_signals": 40,
                "service_industry_relevance": 30,
                "commercial_opportunity": 20,
                "project_technical_capacity": 5,
                "business_contact_info": 5,
                "geographic_relevance": 0,
            },
            eligible_service_statuses={
                "S1-01": "user_confirmed_ready",
                "S2-01": "user_confirmed_conditional",
            },
            withdrawn_service_ids=["S3-01"],
            scope_boundaries=["No structural stamp/sign-off without licensed local partner"],
        )


def _create_snapshot(
    snap_store: ResearchSnapshotStore,
    candidate_id: str,
    snapshot_id: str,
    domain: str,
    company_name: str,
    checksum: str,
    text: str = "Engineering consultancy specializing in BIM coordination, Revit modeling, MEP design, and 50+ engineers.",
) -> ResearchSnapshot:
    page = PageEvidence(
        snapshot_id=snapshot_id,
        evidence_id="EV_01",
        requested_url=f"https://{domain}/services",
        resolved_url=f"https://{domain}/services",
        page_type="SERVICES",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-01-01T00:00:00Z",
        title="BIM & MEP Engineering Services",
        meta_description="BIM and MEP consultancy",
        content_sha256=checksum,
        cleaned_text=text,
        body_content_sha256=checksum,
        extraction_quality_status="CONTENT_VALID",
    )
    return snap_store.create_snapshot(
        candidate_id=candidate_id,
        canonical_domain=domain,
        company_name=company_name,
        pages=[page],
        snapshot_id=snapshot_id,
    )


def _seed_candidate_and_register(
    db_path: Path,
    candidate_id: str,
    domain: str,
    name: str,
    verification_status: str = "Needs Review",
):
    cand_store = CandidateStore(db_path=str(db_path))
    reg_store = LeadRegisterStore(db_path=str(db_path))
    snap_store = ResearchSnapshotStore(db_path=db_path)

    cand = CandidateCompany(
        candidate_id=candidate_id,
        company_name=name,
        company_domain=domain,
        country="Italy",
        city="Milan",
        company_tier=CompanyTier.tier_1,
        discovery_status="qualified",
        qualification_outcome="qualified_for_enrichment",
        manual_review_decision="APPROVED",
        research_status="completed",
        suppressed=False,
        cold_outreach_allowed=True,
    )
    cand_store.save_candidate(cand)
    cand_store.save_contact(
        ContactCandidate(
            contact_id=f"cnt_{candidate_id}",
            first_name="Marco",
            last_name="Rossi",
            full_name="Marco Rossi",
            job_title="BIM Manager",
            work_email=f"info@{domain}",
            email_status="verified",
            email_confidence=95,
        ),
        candidate_id,
    )

    reg = LeadRegisterRecord(
        candidate_id=candidate_id,
        record_number=101,
        company_name=name,
        official_website=f"https://{domain}",
        geographic_location="Milan, Italy",
        business_activities="Architecture & Engineering",
        verification_status=verification_status,
        priority_level="A",
    )
    reg_store.save_record(reg)
    return cand_store, reg_store, snap_store


def test_runtime_qualification_idempotent_stale_and_safety(tmp_path: Path):
    db_path = tmp_path / "qual_runtime.db"
    cid = "cand:domain:studio-alpha.it"
    cand_store, reg_store, snap_store = _seed_candidate_and_register(
        db_path, cid, "studio-alpha.it", "Studio Alpha Srl"
    )

    # Approve one field manually — must never be overwritten by qualification
    reg_store.save_field_review(
        FieldReviewRecord(
            candidate_id=cid,
            field_name="business_activities",
            approved_value="MEP Engineering",
            value_checksum="chk_mep_manual",
            review_state="OPERATOR_APPROVED",
            source_type="operator_manual",
        )
    )

    # Save valid snapshot
    _create_snapshot(snap_store, cid, "snap_v1", "studio-alpha.it", "Studio Alpha Srl", "chk_v1")

    # Save one VALID proposal and one QUARANTINED proposal
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO provider_field_proposals
            (proposal_id, candidate_id, snapshot_id, analysis_id, field_name, proposed_value, provider, model, validation_status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("prop_valid", cid, "snap_v1", "an_v1", "bim_tools_mentioned", "Autodesk Revit", "gemini", "gemini-2.5-flash", "VALID", "2026-01-01T00:00:00Z"),
        )
        conn.execute(
            """
            INSERT INTO provider_field_proposals
            (proposal_id, candidate_id, snapshot_id, analysis_id, field_name, proposed_value, provider, model, validation_status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("prop_quar", cid, "snap_v1", "an_v1", "company_size", "5000 employees", "gemini", "gemini-2.5-flash", "QUARANTINED", "2026-01-01T00:00:00Z"),
        )
        conn.commit()

    kb = _FakeKnowledgeSession()
    ok, _, saved1 = evaluate_and_persist_company_qualification(
        candidate_id=cid,
        cand_store=cand_store,
        reg_store=reg_store,
        snap_store=snap_store,
        actor_id="operator",
        knowledge_session=kb,
    )
    assert ok is True
    assert saved1 is not None
    assert saved1["assessment_version"] == 1
    assert saved1["assessment_status"] == "EVALUATED"
    # Withdrawn service S3-01 must never appear in recommended_pybim_services
    assert all(s.get("service_id") != "S3-01" for s in saved1["assessment"].get("recommended_pybim_services", []))

    # Approved field remains untouched
    reviews_after = reg_store.get_field_reviews(cid)
    assert reviews_after["business_activities"].approved_value == "MEP Engineering"
    assert reviews_after["business_activities"].review_state == "OPERATOR_APPROVED"

    # Idempotent re-evaluation with identical evidence -> still version 1
    ok2, _, saved2 = evaluate_and_persist_company_qualification(
        candidate_id=cid,
        cand_store=cand_store,
        reg_store=reg_store,
        snap_store=snap_store,
        actor_id="operator",
        knowledge_session=kb,
    )
    assert ok2 is True
    assert saved2["assessment_version"] == 1

    # Save a newer snapshot with different checksum -> latest assessment becomes STALE
    snap_v2 = _create_snapshot(
        snap_store,
        cid,
        "snap_v2",
        "studio-alpha.it",
        "Studio Alpha Srl",
        "chk_v2",
        text="Large multidisciplinary engineering group with 300+ engineers, BIM coordination, Revit, and major hospital projects.",
    )

    stale_view = snap_store.get_latest_qualification_assessment(
        cid,
        current_snapshot_checksum=snap_v2.content_checksum,
        current_domain="studio-alpha.it",
    )
    assert stale_view is not None
    assert stale_view["effective_status"] == "STALE"

    # Re-evaluate -> version 2 created
    ok3, _, saved3 = evaluate_and_persist_company_qualification(
        candidate_id=cid,
        cand_store=cand_store,
        reg_store=reg_store,
        snap_store=snap_store,
        actor_id="operator",
        knowledge_session=kb,
    )
    assert ok3 is True
    assert saved3["assessment_version"] == 2
    assert saved3["assessment_status"] == "EVALUATED"


def test_wrong_domain_snapshot_excluded(tmp_path: Path):
    db_path = tmp_path / "qual_domain.db"
    cid = "cand:domain:wrong-site.it"
    cand_store, reg_store, snap_store = _seed_candidate_and_register(
        db_path, cid, "wrong-site.it", "Studio Correct Srl"
    )
    # Persist a snapshot under the wrong domain, then record manual migration to correct-site.it
    _create_snapshot(snap_store, cid, "snap_wrong", "wrong-site.it", "Studio Correct Srl", "chk_wrong")

    dm_store = DomainMigrationStore(db_path=str(db_path))
    ok_dm, msg_dm, _ = dm_store.apply_manual_domain_correction(
        candidate_id=cid,
        proposed_website="https://correct-site.it/",
        correction_type="WRONG_INITIAL_DOMAIN",
        reason="Manual domain correction",
        actor_id="operator",
        candidate_store=cand_store,
        validate_network_ssrf=False,
    )
    assert ok_dm is True, msg_dm

    kb = _FakeKnowledgeSession()
    ok, _, saved = evaluate_and_persist_company_qualification(
        candidate_id=cid,
        cand_store=cand_store,
        reg_store=reg_store,
        snap_store=snap_store,
        actor_id="operator",
        knowledge_session=kb,
    )
    assert ok is True
    assert saved is not None
    # Because wrong-site.it snapshot is excluded and no correct-site.it snapshot exists,
    # qualification must report INSUFFICIENT_EVIDENCE rather than using rejected-domain pages.
    assert saved["assessment_status"] == "INSUFFICIENT_EVIDENCE"
    assert saved["assessment"]["canonical_domain"] == "correct-site.it"


def test_execute_company_analysis_triggers_qualification(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "qual_analysis_hook.db"
    cid = "cand:domain:hook-firm.it"
    cand_store, reg_store, snap_store = _seed_candidate_and_register(
        db_path, cid, "hook-firm.it", "Hook Engineering Srl"
    )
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
    snap = _create_snapshot(snap_store, cid, "snap_hook", "hook-firm.it", "Hook Engineering Srl", "chk_hook")
    reg_rec = reg_store.get_record(cid)

    from sales_engine.research.intelligent_page_selector import RESEARCH_13_FIELDS

    class _FakeLLMResp:
        def __init__(self):
            self.ok = True
            self.status = "SUCCESS"
            payload = {
                f: {
                    "value": "BIM & MEP Engineering, Revit modeling" if "activities" in f else "Hook Engineering Srl",
                    "source_url": "https://hook-firm.it/services",
                    "confidence": 0.9,
                    "is_hypothesis": False,
                }
                for f in RESEARCH_13_FIELDS
            }
            self.content = json.dumps(payload)
            self.parsed_json = payload
            self.input_tokens = 100
            self.output_tokens = 50
            self.estimated_cost_usd = 0.001
            self.actual_cost_usd = 0.001
            self.provider_id = "gemini"
            self.provider_name = "gemini"
            self.model = "gemini-2.5-flash-lite"
            self.model_id = "gemini-2.5-flash-lite"
            self.raw_response = {}
            self.error_code = None
            self.error_message = None
            self.finish_reason = "stop"
            self.usage_certainty = "confirmed"

    class _FakeGateway:
        def generate(self, *args, **kwargs):
            return _FakeLLMResp()

        def execute(self, *args, **kwargs):
            return _FakeLLMResp()

    res = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        provider_id="gemini",
        model="gemini-2.5-flash-lite",
        snapshot_store=snap_store,
        gateway_override=_FakeGateway(),
        reg_record=reg_rec,
        research_mode="FULL_RESEARCH",
    )
    assert res.status == "SUCCESS"
    latest_qual = snap_store.get_latest_qualification_assessment(cid)
    assert latest_qual is not None
    assert latest_qual["assessment_status"] in ("EVALUATED", "INSUFFICIENT_EVIDENCE")


def test_ui_candidate_detail_and_leads_qualification_zero_get_writes(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "ui_qual.db"
    cid = "cand:domain:ui-firm.it"

    with open_authenticated_test_client(db_file, role="operator") as sess:
        cand_store, reg_store, _ = _seed_candidate_and_register(
            db_file, cid, "ui-firm.it", "UI Engineering Srl"
        )
        snap_store = ResearchSnapshotStore()
        # Mark candidate OPERATOR_REVIEWED so it appears in Qualified Leads
        reg = reg_store.get_record(cid)
        reg.verification_status = "OPERATOR_REVIEWED"
        reg.business_activities = "BIM coordination, Revit modeling"
        reg_store.save_record(reg)

        _create_snapshot(snap_store, cid, "snap_ui", "ui-firm.it", "UI Engineering Srl", "chk_ui")

        # Ensure zero LLM calls occur during any UI route
        def _fail_llm(*args, **kwargs):
            raise AssertionError("LLM gateway must not be called during qualification UI actions")

        monkeypatch.setattr(
            "sales_engine.research.company_analysis_service.build_analysis_gateway",
            _fail_llm,
        )

        # 1. GET Candidate Detail before evaluation: zero DB writes, shows NOT_EVALUATED
        resp_get1 = sess.client.get(f"/sales/candidates/{cid}")
        assert resp_get1.status_code == 200
        assert "company-qualification-card" in resp_get1.text
        assert "NOT_EVALUATED" in resp_get1.text
        assert "Evaluate Company" in resp_get1.text
        assert snap_store.get_latest_qualification_assessment(cid) is None

        # 2. GET Qualified Leads before evaluation: zero DB writes, shows NOT_EVALUATED
        resp_leads1 = sess.client.get("/sales/leads")
        assert resp_leads1.status_code == 200
        assert "UI Engineering Srl" in resp_leads1.text
        assert "NOT_EVALUATED" in resp_leads1.text
        assert snap_store.get_latest_qualification_assessment(cid) is None

        # 3. POST /qualify-assess with valid CSRF
        csrf_tok = sess.client.cookies.get("sales_csrf_token")
        resp_post = sess.client.post(
            f"/sales/candidates/{cid}/qualify-assess",
            data={"csrf_token": csrf_tok},
            follow_redirects=False,
        )
        assert resp_post.status_code == 303

        saved = snap_store.get_latest_qualification_assessment(cid)
        assert saved is not None
        assert saved["assessment_status"] == "OPERATOR_REVIEWED"

        # 4. GET Candidate Detail after evaluation: shows OPERATOR_REVIEWED and Re-evaluate
        resp_get2 = sess.client.get(f"/sales/candidates/{cid}")
        assert resp_get2.status_code == 200
        assert "OPERATOR_REVIEWED" in resp_get2.text
        assert "Re-evaluate" in resp_get2.text

        # 5. GET Qualified Leads after evaluation: shows OPERATOR_REVIEWED & preserves Ready to Email
        resp_leads2 = sess.client.get("/sales/leads")
        assert resp_leads2.status_code == 200
        assert "OPERATOR_REVIEWED" in resp_leads2.text
        assert "Ready to Email" in resp_leads2.text
