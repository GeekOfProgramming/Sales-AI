"""
tests/test_multi_provider_research_02m05.py
PHASE-02M-05: Focused synthetic QA for 4 research modes (FULL_RESEARCH, MISSING_FIELDS,
SELECTED_FIELDS, CROSS_VERIFICATION), explicit provider switching, checkpoint compatibility,
field-level proposal persistence, consolidation & identical-source deduplication,
cross-verification outcomes, operator acceptance endpoint, and cross-provider replay safety.

Zero live API calls, zero operational DB access, mocked providers only.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

from sales_engine.candidates.candidate_store import CandidateCompany, CandidateStore
from sales_engine.candidates.models import DiscoveryStatus, QualificationOutcome
from sales_engine.leads.register_models import FieldReviewRecord, LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore, compute_field_checksum
from sales_engine.llm_gateway.contracts import LLMResponse
from sales_engine.llm_gateway.six_provider_registry import GLOBAL_MULTI_PROVIDER_COOLDOWN
from sales_engine.research.company_analysis_service import (
    LEAD_REGISTER_13_FIELDS_SCHEMA,
    execute_company_analysis,
)
from sales_engine.research.domain_migration import DomainMigrationStore
from sales_engine.research.multi_provider_research import (
    consolidate_field_proposals,
    evaluate_cross_verification_outcome,
    validate_selected_fields,
)
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture(autouse=True)
def _clean_cooldowns():
    GLOBAL_MULTI_PROVIDER_COOLDOWN.clear_all()
    yield
    GLOBAL_MULTI_PROVIDER_COOLDOWN.clear_all()


def _extract_input(html: str, name: str) -> str:
    m = re.search(rf'name="{re.escape(name)}"(?:\s+id="[^"]*")?\s+value="([^"]*)"', html)
    if m:
        return m.group(1)
    m2 = re.search(rf'value="([^"]*)"\s+name="{re.escape(name)}"', html)
    return m2.group(1) if m2 else ""


def _payload(overrides: Dict[str, tuple]) -> Dict[str, Any]:
    out = {}
    for fn in LEAD_REGISTER_13_FIELDS_SCHEMA["properties"]:
        if fn in overrides:
            val, src, exc = overrides[fn]
            out[fn] = {
                "value": val,
                "confidence": 0.92,
                "evidence_excerpt": exc,
                "source_url": src,
                "is_hypothesis": False,
            }
        else:
            out[fn] = {
                "value": "Not Found",
                "confidence": 0.0,
                "evidence_excerpt": "",
                "source_url": "",
                "is_hypothesis": False,
            }
    return out


def _setup_env(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "sales_outreach.db"
    research_db = tmp_path / "research_cache.sqlite3"
    ledger_db = tmp_path / "llm_budget_ledger.db"

    monkeypatch.setenv("SALESAI_DB_PATH", str(db_file))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(research_db))
    monkeypatch.setenv("SALESAI_LLM_LEDGER_DB", str(ledger_db))

    cand_store = CandidateStore(db_path=db_file)
    reg_store = LeadRegisterStore(db_path=db_file)
    snap_store = ResearchSnapshotStore(db_path=research_db)

    cid = "cand:domain:synth-multi-02m05.it"
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Synth Multi-AI S.r.l.",
            company_domain="synth-multi-02m05.it",
            country="Italy",
            discovery_status=DiscoveryStatus.discovered,
            qualification_outcome=QualificationOutcome.qualified_for_enrichment,
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            company_name="Synth Multi-AI S.r.l.",
            legal_identity="Synth Multi-AI S.r.l.",
            geographic_location="Torino, Italy",
            telephone_numbers="+39 011 000000",
            business_activities="BIM coordination",
            official_website="https://synth-multi-02m05.it/",
            responsible_person="Not Found",
            descriptions_and_notes="Test",
            job_advertisement_links="Not Found",
            other_links_and_references="Not Found",
            contact_email_addresses="Not Found",
            provenance_source="operator_edited",
            verification_status="PARTIAL",
        )
    )
    reg_store.save_field_review(
        FieldReviewRecord(
            candidate_id=cid,
            field_name="company_name",
            approved_value="Synth Multi-AI S.r.l.",
            value_checksum=compute_field_checksum("Synth Multi-AI S.r.l."),
            review_state="OPERATOR_APPROVED",
            reviewed_at="2026-12-12T10:00:00Z",
            source_type="operator_manual",
        )
    )
    p1 = PageEvidence(
        snapshot_id="snap_02m05",
        evidence_id="ev_01",
        requested_url="https://synth-multi-02m05.it/",
        resolved_url="https://synth-multi-02m05.it/",
        page_type="HOME",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-12T10:00:00Z",
        title="Home",
        meta_description="",
        content_sha256="sha_home",
        cleaned_text="Synth Multi-AI S.r.l. BIM coordination in Torino. Director: Ing. Marco Verdi.",
        extraction_quality_status="USABLE_CONTENT",
    )
    p2 = PageEvidence(
        snapshot_id="snap_02m05",
        evidence_id="ev_02",
        requested_url="https://synth-multi-02m05.it/contatti",
        resolved_url="https://synth-multi-02m05.it/contatti",
        page_type="CONTACT",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-12T10:00:00Z",
        title="Contatti",
        meta_description="",
        content_sha256="sha_contact",
        cleaned_text="Contatti: info@synth-multi-02m05.it, Direttore Tecnico: Ing. Marco Verdi.",
        extraction_quality_status="USABLE_CONTENT",
    )
    snap = snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain="synth-multi-02m05.it",
        company_name="Synth Multi-AI S.r.l.",
        pages=[p1, p2],
        snapshot_id="snap_02m05",
    )
    return {
        "db_file": db_file,
        "research_db": research_db,
        "cand_store": cand_store,
        "reg_store": reg_store,
        "snap_store": snap_store,
        "snap": snap,
        "cid": cid,
    }


def test_01_four_modes_prompt_scope_selected_fields_validation_and_provider_switching(tmp_path: Path, monkeypatch):
    env = _setup_env(tmp_path, monkeypatch)
    cid = env["cid"]

    # 1. SELECTED_FIELDS rejects invalid field IDs
    ok_bad, _, err_bad = validate_selected_fields(["nonexistent_field"])
    assert ok_bad is False and "invalid" in (err_bad or "").lower()

    rec_bad = execute_company_analysis(
        snapshot=env["snap"],
        candidate_id=cid,
        snapshot_store=env["snap_store"],
        research_mode="SELECTED_FIELDS",
        selected_fields=["bogus_field"],
    )
    assert rec_bad.status == "FAILED"

    prompts_seen: List[str] = []

    class _MockProvGW:
        def __init__(self, prov: str, mod: str, data: Dict[str, Any]):
            self.prov = prov
            self.mod = mod
            self.data = data

        def generate(self, req):
            prompts_seen.append(req.prompt)
            return LLMResponse(
                content=json.dumps(self.data),
                parsed_json=self.data,
                input_tokens=400,
                output_tokens=150,
                provider=self.prov,
                model=self.mod,
                task_id=req.task_id,
                request_id=req.request_id,
            )

    # 2. Gemini runs SELECTED_FIELDS on responsible_person
    gw_gem = _MockProvGW(
        "gemini",
        "gemini-3.5-flash-lite",
        _payload({"responsible_person": ("Ing. Marco Verdi", "https://synth-multi-02m05.it/", "Director: Ing. Marco Verdi")}),
    )
    rec_gem = execute_company_analysis(
        snapshot=env["snap"],
        candidate_id=cid,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        snapshot_store=env["snap_store"],
        gateway_override=gw_gem,
        research_mode="SELECTED_FIELDS",
        selected_fields=["responsible_person"],
    )
    assert rec_gem.status == "SUCCESS"
    assert "TASK MODE: SELECTED_FIELDS" in prompts_seen[-1]
    assert "responsible_person" in prompts_seen[-1]

    # 3. Explicit switch to OpenAI on SAME snapshot & SAME cycle (no recrawl, no cycle reset, no checkpoint confusion!)
    gw_oai = _MockProvGW(
        "openai",
        "gpt-4o-mini",
        _payload({"responsible_person": ("Ing. Marco Verdi", "https://synth-multi-02m05.it/", "Director: Ing. Marco Verdi")}),
    )
    rec_oai = execute_company_analysis(
        snapshot=env["snap"],
        candidate_id=cid,
        provider_id="openai",
        model="gpt-4o-mini",
        snapshot_store=env["snap_store"],
        gateway_override=gw_oai,
        research_mode="SELECTED_FIELDS",
        selected_fields=["responsible_person"],
    )
    assert rec_oai.status == "SUCCESS"
    assert rec_oai.cycle_id == rec_gem.cycle_id  # Single cumulative cycle preserved!
    assert len(prompts_seen) == 2  # Gemini checkpoint NOT reused for OpenAI!

    # Proposals from both providers persisted without auto-approving responsible_person!
    props = env["snap_store"].list_provider_field_proposals(cid, env["snap"].snapshot_id)
    assert len(props) == 2
    assert "responsible_person" not in env["reg_store"].get_field_reviews(cid)


def test_02_consolidation_identical_source_dedup_conflicts_and_cross_verification(tmp_path: Path, monkeypatch):
    env = _setup_env(tmp_path, monkeypatch)

    # 1. Identical source (same URL + same sha256) from two models -> independent_sources_count == 1 (NOT independent corroboration!)
    cons_same = consolidate_field_proposals(
        proposals=[
            {
                "field_name": "responsible_person",
                "proposed_value": "Ing. Marco Verdi",
                "provider": "gemini",
                "source_url": "https://synth-multi-02m05.it/",
                "source_content_sha256": "sha_home",
                "validation_status": "VALID",
            },
            {
                "field_name": "responsible_person",
                "proposed_value": "Ing. Marco Verdi",
                "provider": "openai",
                "source_url": "https://synth-multi-02m05.it/",
                "source_content_sha256": "sha_home",
                "validation_status": "VALID",
            },
        ],
    )
    assert cons_same["responsible_person"]["independent_sources_count"] == 1
    assert cons_same["responsible_person"]["consolidation_status"] == "NEW_SUPPORTED_VALUE"

    # 2. Conflicting values -> CONFLICTING_VALUE (never resolved by model voting)
    cons_conf = consolidate_field_proposals(
        proposals=[
            {
                "field_name": "responsible_person",
                "proposed_value": "Ing. Marco Verdi",
                "provider": "gemini",
                "source_url": "https://synth-multi-02m05.it/",
                "source_content_sha256": "sha_home",
                "validation_status": "VALID",
            },
            {
                "field_name": "responsible_person",
                "proposed_value": "Ing. Luigi Bianchi",
                "provider": "openai",
                "source_url": "https://synth-multi-02m05.it/contatti",
                "source_content_sha256": "sha_contact",
                "validation_status": "VALID",
            },
        ],
    )
    assert cons_conf["responsible_person"]["consolidation_status"] == "CONFLICTING_VALUE"
    assert cons_conf["responsible_person"]["has_conflict_warning"] is True

    # 3. Cross-verification outcomes (SUPPORTED, CONTRADICTED, INSUFFICIENT_EVIDENCE, UNVERIFIABLE)
    urls = {"https://synth-multi-02m05.it/", "https://synth-multi-02m05.it/contatti"}
    assert evaluate_cross_verification_outcome(
        field_name="company_name",
        existing_claim="Synth Multi-AI S.r.l.",
        model_proposal={"value": "Synth Multi-AI S.r.l.", "evidence_excerpt": "Synth Multi-AI", "source_url": "https://synth-multi-02m05.it/"},
        snapshot_urls=urls,
    )["outcome"] == "SUPPORTED"
    assert evaluate_cross_verification_outcome(
        field_name="company_name",
        existing_claim="Other Corp S.p.A.",
        model_proposal={"value": "Synth Multi-AI S.r.l.", "evidence_excerpt": "Synth Multi-AI", "source_url": "https://synth-multi-02m05.it/"},
        snapshot_urls=urls,
    )["outcome"] == "CONTRADICTED"
    assert evaluate_cross_verification_outcome(
        field_name="company_name",
        existing_claim="Not Found",
        model_proposal={"value": "Synth Multi-AI S.r.l.", "evidence_excerpt": "Synth Multi-AI", "source_url": "https://synth-multi-02m05.it/"},
        snapshot_urls=urls,
    )["outcome"] == "UNVERIFIABLE"
    assert evaluate_cross_verification_outcome(
        field_name="company_name",
        existing_claim="Synth Multi-AI S.r.l.",
        model_proposal={"value": "Not Found", "evidence_excerpt": "", "source_url": ""},
        snapshot_urls=urls,
    )["outcome"] == "INSUFFICIENT_EVIDENCE"


def test_03_operator_ui_cross_verification_and_explicit_proposal_acceptance(tmp_path: Path, monkeypatch):
    env = _setup_env(tmp_path, monkeypatch)
    cid = env["cid"]

    # Seed proposals: one valid, one quarantined
    env["snap_store"].save_provider_field_proposals([
        {
            "proposal_id": "pfp_valid_01",
            "candidate_id": cid,
            "snapshot_id": env["snap"].snapshot_id,
            "analysis_id": "an_01",
            "field_name": "responsible_person",
            "proposed_value": "Ing. Marco Verdi",
            "provider": "gemini",
            "model": "gemini-3.5-flash-lite",
            "source_url": "https://synth-multi-02m05.it/",
            "evidence_excerpt": "Director: Ing. Marco Verdi",
            "source_content_sha256": "sha_home",
            "task_mode": "CROSS_VERIFICATION",
            "validation_status": "VALID",
            "verification_outcome": "SUPPORTED",
        },
        {
            "proposal_id": "pfp_quar_01",
            "candidate_id": cid,
            "snapshot_id": env["snap"].snapshot_id,
            "analysis_id": "an_01",
            "field_name": "contact_email_addresses",
            "proposed_value": "fake@invented.it",
            "provider": "openai",
            "model": "gpt-4o-mini",
            "source_url": "",
            "evidence_excerpt": "",
            "task_mode": "MISSING_FIELDS",
            "validation_status": "QUARANTINED",
        },
    ])

    with open_authenticated_test_client(env["db_file"], role="operator") as auth_sess:
        client = auth_sess.client
        r_rr = client.get(f"/sales/candidates/{cid}/research")
        assert r_rr.status_code == 200
        html = r_rr.text
        assert "Multi-Provider Field Proposals" in html
        assert "Ing. Marco Verdi" in html
        assert "SELECTED_FIELDS (Target Specific Fields)" in html
        assert "CROSS_VERIFICATION (Verify Existing Claims)" in html

        csrf = _extract_input(html, "csrf_token")
        # Quarantined proposal CANNOT be accepted
        r_q = client.post(
            f"/sales/candidates/{cid}/research/accept-proposal",
            data={"csrf_token": csrf, "proposal_id": "pfp_quar_01", "operator_confirmed": "1"},
            follow_redirects=False,
        )
        assert r_q.status_code == 303
        assert "error=" in r_q.headers["location"]

        # Valid proposal CAN be explicitly accepted without auto-finalizing!
        r_ok = client.post(
            f"/sales/candidates/{cid}/research/accept-proposal",
            data={"csrf_token": csrf, "proposal_id": "pfp_valid_01", "operator_confirmed": "1"},
            follow_redirects=False,
        )
        assert r_ok.status_code == 303
        assert "message=" in r_ok.headers["location"]
        revs = env["reg_store"].get_field_reviews(cid)
        assert revs["responsible_person"].approved_value == "Ing. Marco Verdi"
        assert revs["responsible_person"].source_type == "llm_analysis:gemini"
        assert env["reg_store"].get_explicit_record(cid).verification_status != "OPERATOR_REVIEWED"
