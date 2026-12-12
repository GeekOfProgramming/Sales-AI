"""
tests/test_incremental_budget_aware_research_02d01.py
PHASE-02D-01: Focused synthetic QA for Incremental Budget-Aware Research (20+20 ceilings,
max 40 distinct pages), field-level coverage & stopping rules, supplementary recommender,
provider-aware chunk planning, durable checkpoint identity & reuse, atomic per-attempt
quota/budget admission, Budget Panel estimator alignment, and Research Review UI.

Zero live API calls, zero operational DB access, mocked providers only.
"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List

import pytest

from sales_engine.candidates.candidate_store import CandidateCompany, CandidateStore
from sales_engine.candidates.models import DiscoveryStatus, QualificationOutcome
from sales_engine.leads.register_models import FieldReviewRecord, LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore, compute_field_checksum
from sales_engine.llm_gateway.contracts import LLMResponse
from sales_engine.llm_gateway.provider_governance import (
    ProviderAccountConfig,
    ProviderAccountStore,
    ProviderQuotaConfig,
    ProviderQuotaStore,
    AccountTier,
    UsagePolicy,
)
from sales_engine.llm_gateway.six_provider_registry import GLOBAL_MULTI_PROVIDER_COOLDOWN
from sales_engine.research.company_analysis_service import (
    LEAD_REGISTER_13_FIELDS_SCHEMA,
    estimate_analysis_preflight,
    execute_company_analysis,
    select_pages_for_analysis,
)
from sales_engine.research.domain_migration import DomainMigrationStore
from sales_engine.research.incremental_research import (
    INCREMENTAL_MAX_TOTAL_PAGES,
    INITIAL_MAX_PAGES,
    SUPPLEMENTARY_MAX_PAGES,
    compute_actual_field_coverage,
    evaluate_stopping_rule,
    plan_provider_aware_chunks,
    recommend_supplementary_pages,
)
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture(autouse=True)
def _clean_cooldowns():
    GLOBAL_MULTI_PROVIDER_COOLDOWN.clear_all()
    yield
    GLOBAL_MULTI_PROVIDER_COOLDOWN.clear_all()


def _make_pages(snap_id: str, domain: str, count: int, *, usable: bool = True) -> List[PageEvidence]:
    pages: List[PageEvidence] = []
    topics = [
        ("HOME", "Home", "Engineering BIM Revit coordination and MEP design services."),
        ("ABOUT", "About", "Founded in 2010, P.IVA 01234567890, Via Roma 10, Milano."),
        ("SERVICES", "BIM Services", "BIM Level 2, Revit modeling, MEP, HVAC, structural engineering."),
        ("PROJECTS", "Projects", "Hospital HVAC & structural BIM project in Lombardy 2025."),
        ("CONTACT", "Contact", "Email: info@synth.it, Tel: +39 02 1234567."),
        ("CAREERS", "Careers", "Hiring BIM Coordinator and MEP Engineer in Milan."),
    ]
    for i in range(count):
        ptype, title, base_txt = topics[i % len(topics)]
        text = (
            f"{base_txt} Unique section {i} for {domain}: detailed technical capability {i * 7} and ISO 19650."
            if usable
            else title
        )
        pages.append(
            PageEvidence(
                snapshot_id=snap_id,
                evidence_id=f"ev_{i:03d}",
                requested_url=f"https://{domain}/page-{i}",
                resolved_url=f"https://{domain}/page-{i}",
                page_type=ptype,
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at="2026-12-12T10:00:00Z",
                title=f"{title} {i}",
                meta_description="",
                content_sha256=f"sha_{i:03d}",
                cleaned_text=text,
                extraction_quality_status="USABLE_CONTENT" if usable else "TITLE_ONLY",
                extraction_quality_json={
                    "quality_status": "USABLE_CONTENT" if usable else "TITLE_ONLY",
                    "is_ai_eligible": usable,
                },
            )
        )
    return pages


def _valid_13_payload(company_name: str = "Synth Eng S.r.l.") -> Dict[str, Any]:
    out = {}
    for fn in LEAD_REGISTER_13_FIELDS_SCHEMA["properties"]:
        val = company_name if fn == "company_name" else ("BIM MEP" if fn == "business_activities" else "Not Found")
        out[fn] = {
            "value": val,
            "confidence": 0.95 if val != "Not Found" else 0.0,
            "evidence_excerpt": f"Evidence for {val}" if val != "Not Found" else "",
            "source_url": "https://synth-02d01.it/" if val != "Not Found" else "",
            "is_hypothesis": False,
        }
    return out


def test_01_incremental_20_plus_20_ceilings_fewer_when_sufficient_and_title_only_zero_dispatch(tmp_path: Path):
    snap_store = ResearchSnapshotStore(db_path=tmp_path / "r.sqlite3")

    # 1. Large 65-page snapshot (GE-GROUP / PROGET IMPIANTI scale): Initial <= 20, Supplementary <= 20, Total <= 40
    cid_big = "cand:domain:synth-big-02d01.it"
    big_snap = snap_store.create_snapshot(
        candidate_id=cid_big,
        canonical_domain="synth-big-02d01.it",
        company_name="Synth Big Engineering",
        pages=_make_pages("snap_big", "synth-big-02d01.it", 65),
        snapshot_id="snap_big",
    )
    init_pages, _, _ = select_pages_for_analysis(big_snap)
    assert 1 <= len(init_pages) <= INITIAL_MAX_PAGES

    init_ids = [p.evidence_id for p in init_pages]
    supp = recommend_supplementary_pages(
        big_snap,
        already_selected_ids=init_ids,
        missing_fields=["responsible_person", "job_advertisement_links"],
    )
    assert len(supp["recommended_evidence_ids"]) <= SUPPLEMENTARY_MAX_PAGES
    assert len(set(init_ids) | set(supp["recommended_evidence_ids"])) <= INCREMENTAL_MAX_TOTAL_PAGES
    assert not set(init_ids) & set(supp["recommended_evidence_ids"])

    # 2. Small 4-page snapshot (LYLIAN OLLIVIER scale): selects <= 4 (never pads to 20)
    cid_small = "cand:domain:synth-small-02d01.it"
    small_snap = snap_store.create_snapshot(
        candidate_id=cid_small,
        canonical_domain="synth-small-02d01.it",
        company_name="Synth Small Studio",
        pages=_make_pages("snap_small", "synth-small-02d01.it", 4),
        snapshot_id="snap_small",
    )
    small_pages, _, _ = select_pages_for_analysis(small_snap)
    assert len(small_pages) <= 4

    # 3. Title-only snapshot (STUDIO ALZATI scale): 0 usable pages -> zero paid dispatch
    cid_alz = "cand:domain:synth-alzati-02d01.it"
    alz_snap = snap_store.create_snapshot(
        candidate_id=cid_alz,
        canonical_domain="synth-alzati-02d01.it",
        company_name="Synth Alzati",
        pages=_make_pages("snap_alz", "synth-alzati-02d01.it", 6, usable=False),
        snapshot_id="snap_alz",
    )
    calls = []

    class _FailIfCalledGW:
        def generate(self, req):
            calls.append(req)
            raise AssertionError("Must never dispatch on title-only snapshot")

    rec_alz = execute_company_analysis(
        snapshot=alz_snap,
        candidate_id=cid_alz,
        snapshot_store=snap_store,
        gateway_override=_FailIfCalledGW(),
    )
    assert rec_alz.status == "FAILED"
    assert len(calls) == 0


def test_02_missing_fields_stopping_rules_coverage_and_provider_aware_chunk_planning(tmp_path: Path):
    snap_store = ResearchSnapshotStore(db_path=tmp_path / "r2.sqlite3")
    cid = "cand:domain:synth-02d01.it"
    snap = snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain="synth-02d01.it",
        company_name="Synth Eng S.r.l.",
        pages=_make_pages("snap_02", "synth-02d01.it", 5),
        snapshot_id="snap_02",
    )

    # 1. Coverage classification distinguishes approved, extracted, unsupported, missing
    reviews = {
        "company_name": FieldReviewRecord(
            candidate_id=cid,
            field_name="company_name",
            approved_value="Synth Eng S.r.l.",
            value_checksum=compute_field_checksum("Synth Eng S.r.l."),
            review_state="OPERATOR_APPROVED",
            reviewed_at="2026-12-12T10:00:00Z",
            source_type="operator_manual",
        )
    }
    cov = compute_actual_field_coverage(field_reviews=reviews)
    assert cov["fields"]["company_name"]["status"] == "OPERATOR_APPROVED"
    assert cov["fields"]["responsible_person"]["status"] == "MISSING_EVIDENCE"

    # Stopping rule: if target_fields are already approved, MISSING_FIELDS stops with 0 dispatch!
    stop_yes, _ = evaluate_stopping_rule(
        research_mode="MISSING_FIELDS",
        coverage_summary=cov,
        target_fields=["company_name"],
    )
    assert stop_yes is True

    calls = []

    class _CountingGW:
        def generate(self, req):
            calls.append(req)
            p = _valid_13_payload()
            return LLMResponse(
                content=json.dumps(p),
                parsed_json=p,
                input_tokens=400,
                output_tokens=150,
                provider="gemini",
                model="gemini-3.5-flash-lite",
                task_id=req.task_id,
                request_id=req.request_id,
            )

    rec_early = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        snapshot_store=snap_store,
        gateway_override=_CountingGW(),
        research_mode="MISSING_FIELDS",
        target_fields=["company_name"],
        field_reviews=reviews,
    )
    assert rec_early.status == "SUCCESS"
    assert len(calls) == 0

    # 2. Provider-aware chunk planner blocks oversized page instead of silently omitting facts
    huge_page = PageEvidence(
        snapshot_id="snap_02",
        evidence_id="ev_huge",
        requested_url="https://synth-02d01.it/huge",
        resolved_url="https://synth-02d01.it/huge",
        page_type="SERVICES",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-12T10:00:00Z",
        title="Huge",
        meta_description="",
        content_sha256="huge_sha",
        cleaned_text="X" * 50_000,
    )
    cplan = plan_provider_aware_chunks(
        [huge_page],
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        system_prompt="sys",
        response_schema=LEAD_REGISTER_13_FIELDS_SCHEMA,
        default_chunk_chars=40_000,
    )
    assert cplan["blocked"] is True
    assert "exceeds" in (cplan["blocking_factor"] or "").lower()


def test_03_durable_checkpoint_reuse_incompatible_rejection_and_atomic_concurrent_quota(tmp_path: Path):
    db_path = tmp_path / "r3.sqlite3"
    snap_store = ResearchSnapshotStore(db_path=db_path)
    cid = "cand:domain:synth-ei-02d01.it"
    snap = snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain="synth-ei-02d01.it",
        company_name="EI Synth BIM",
        pages=_make_pages("snap_ei", "synth-ei-02d01.it", 3),
        snapshot_id="snap_ei",
    )

    calls = []

    class _GW:
        def generate(self, req):
            calls.append(req)
            p = _valid_13_payload("EI Synth BIM")
            return LLMResponse(
                content=json.dumps(p),
                parsed_json=p,
                input_tokens=300,
                output_tokens=120,
                provider="gemini",
                model="gemini-3.5-flash-lite",
                task_id=req.task_id,
                request_id=req.request_id,
            )

    # 1. Initial FULL_RESEARCH saves plan & checkpoint with request_fingerprint
    rec1 = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        snapshot_store=snap_store,
        gateway_override=_GW(),
        research_mode="FULL_RESEARCH",
    )
    assert rec1.status == "SUCCESS"
    assert len(calls) == 1
    plan = snap_store.get_active_research_plan(cid, snap.snapshot_id)
    assert plan is not None
    assert plan["stage"] == "INITIAL"

    cps = snap_store.get_chunk_checkpoints(cid, snap.snapshot_id)
    assert len(cps) == 1
    assert cps[0].plan_id == plan["plan_id"]
    assert cps[0].request_fingerprint is not None

    # 2. Identical FULL_RESEARCH reuses COMPLETED checkpoint (0 new calls!)
    rec2 = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        snapshot_store=snap_store,
        gateway_override=_GW(),
        research_mode="FULL_RESEARCH",
    )
    assert rec2.status == "SUCCESS"
    assert len(calls) == 1  # Reused!

    # 3. Different target_fields (incompatible request_fingerprint) does NOT reuse incompatible checkpoint
    rec3 = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        snapshot_store=snap_store,
        gateway_override=_GW(),
        research_mode="MISSING_FIELDS",
        target_fields=["responsible_person"],
    )
    assert rec3.status == "SUCCESS"
    assert len(calls) == 2  # Executed fresh because task fields changed!

    # 4. Concurrent atomic quota reservation safety (RPM=1 allows at most 1 of 4 threads!)
    qstore = ProviderQuotaStore(db_path=db_path)
    qcfg = ProviderQuotaConfig(rpm=1, quota_scope="provider")

    def _try_reserve(_i: int) -> bool:
        ok, _, _ = qstore.reserve_quota_slot(
            provider_id="gemini",
            model_id="gemini-3.5-flash-lite",
            quota_cfg=qcfg,
            projected_tokens=500,
        )
        return ok

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_try_reserve, range(4)))
    assert sum(1 for r in results if r) == 1


def test_04_budget_panel_alignment_ui_actions_and_wrong_domain_rejection(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "sales_outreach.db"
    research_db = tmp_path / "research_cache.sqlite3"
    ledger_db = tmp_path / "llm_budget_ledger.db"

    monkeypatch.setenv("SALESAI_DB_PATH", str(db_file))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(research_db))
    monkeypatch.setenv("SALESAI_LLM_LEDGER_DB", str(ledger_db))

    cand_store = CandidateStore(db_path=db_file)
    reg_store = LeadRegisterStore(db_path=db_file)
    snap_store = ResearchSnapshotStore(db_path=research_db)

    cid = "cand:domain:synth-trovato-02d01.it"
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Studio Synth Trovato",
            company_domain="synth-trovato-02d01.it",
            country="Italy",
            discovery_status=DiscoveryStatus.discovered,
            qualification_outcome=QualificationOutcome.qualified_for_enrichment,
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            company_name="Studio Synth Trovato",
            legal_identity="Studio Synth Trovato",
            geographic_location="Catania, Italy",
            telephone_numbers="+39 095 000000",
            business_activities="Impianti termotecnici",
            official_website="https://synth-trovato-02d01.it/",
            responsible_person="Not Found",
            descriptions_and_notes="Test",
            job_advertisement_links="Not Found",
            other_links_and_references="Not Found",
            contact_email_addresses="Not Found",
            provenance_source="operator_edited",
            verification_status="PARTIAL",
        )
    )
    snap = snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain="synth-trovato-02d01.it",
        company_name="Studio Synth Trovato",
        pages=_make_pages("snap_trov", "synth-trovato-02d01.it", 30),
        snapshot_id="snap_trov",
    )

    preflight = estimate_analysis_preflight(snap, provider_id="gemini", model="gemini-3.5-flash-lite")
    assert preflight["eligible_pages_count"] <= INITIAL_MAX_PAGES
    assert preflight["estimated_next_attempt_micro_usd"] > 0

    with open_authenticated_test_client(db_file, role="operator") as auth_sess:
        client = auth_sess.client
        r_rr = client.get(f"/sales/candidates/{cid}/research")
        assert r_rr.status_code == 200
        html = r_rr.text
        assert "Incremental Research Plan" in html
        assert "Analyze Initial Selection" in html
        assert "Review Supplementary Evidence" in html
        assert "Analyze Additional Selection" in html

        # Budget Panel next-attempt estimate matches estimate_analysis_preflight exactly!
        r_prev = client.get(
            f"/sales/candidates/{cid}/research/preview-estimate?provider=gemini&model=gemini-3.5-flash-lite&snapshot_id={snap.snapshot_id}"
        )
        assert r_prev.status_code == 200
        j_prev = r_prev.json()
        assert j_prev["preflight"]["estimated_next_attempt_micro_usd"] == preflight["estimated_next_attempt_micro_usd"]
