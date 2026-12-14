"""
tests/test_hybrid_discovery_runtime_02f02.py
PHASE-02F-02: Focused synthetic QA for Hybrid & AI-Assisted Discovery Runtime Integration.

Zero live API calls, zero operational DBs, zero real crawling.
"""

from __future__ import annotations

import json
from pathlib import Path

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.discovery_v2.hybrid_discovery import (
    DiscoveryBudgetStore,
    assess_candidate_hybrid,
    estimate_hybrid_discovery_preflight,
)
from sales_engine.discovery_v2.scope import DiscoveryRunner, DiscoveryScope, DiscoveryScopeStore
from sales_engine.discovery_v2.strategic_scorer import StrategicObservation
from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from tests.support.authenticated_client import open_authenticated_test_client


def test_local_mode_zero_llm_and_fail_closed_admission(tmp_path: Path):
    db_path = str(tmp_path / "hybrid_disc.db")
    profile = DiscoveryStrategyProfile()
    obs = [
        StrategicObservation(
            url="https://studio-bim.it/servizi",
            title="Studio BIM & MEP Engineering",
            snippet="Progettazione MEP, Revit, coordinamento BIM a Milano.",
            domain="studio-bim.it",
            country="Italy",
            is_official_site=True,
        )
    ]

    # 1. LOCAL mode never calls LLM
    ev_local, meta_local = assess_candidate_hybrid(
        assessment_mode="LOCAL",
        candidate_id="cand:domain:studio-bim.it",
        company_name="Studio BIM Srl",
        domain="studio-bim.it",
        observations=obs,
        strategy=profile,
        db_path=db_path,
    )
    assert ev_local.strategic_fit_score >= 40
    assert meta_local["assessment_mode"] == "LOCAL"
    assert meta_local["ai_status"] == "NOT_REQUESTED"

    # 2. HYBRID without credentials/admission fails closed (never silently substitutes LOCAL)
    ev_blk, meta_blk = assess_candidate_hybrid(
        assessment_mode="HYBRID",
        candidate_id="cand:domain:studio-bim.it",
        company_name="Studio BIM Srl",
        domain="studio-bim.it",
        observations=obs,
        strategy=profile,
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        db_path=db_path,
    )
    assert meta_blk["assessment_mode"] == "HYBRID"
    assert meta_blk["ai_status"] == "BLOCKED_ADMISSION"
    assert meta_blk["requires_operator_review"] is True
    assert ev_blk.strategic_fit_score == ev_local.strategic_fit_score

    # 3. Commercially blocked / unpriced providers fail preflight
    pre_cohere = estimate_hybrid_discovery_preflight(provider_id="cohere", model_id="command-r-08-2024", db_path=db_path)
    assert pre_cohere["admitted"] is False
    pre_groq = estimate_hybrid_discovery_preflight(provider_id="groq", model_id="llama-3.3-70b-versatile", db_path=db_path)
    assert pre_groq["admitted"] is False
    assert pre_groq["estimated_max_usd"] is None


def test_orchestrator_hybrid_mode_mocked_and_invalid_json(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "mock_brave_key_no_network")
    db_path = str(tmp_path / "orch_hybrid.db")
    scope_store = DiscoveryScopeStore(db_path=db_path)
    scope = DiscoveryScope(
        scope_id="scope_hyb_01",
        scope_name="Hybrid Test Scope",
        markets=["Italy"],
        languages=["it"],
        source_ids=["brave_job_search"],
        discovery_modes=[],
        required_signals=["bim", "revit"],
    )
    scope_store.save_scope(scope)
    orch = DiscoveryRunner(scope_store=scope_store, candidate_store=CandidateStore(db_path=db_path))

    def _fake_brave(query: str):
        return [
            {
                "title": "Ingegneria BIM Milano - Studio Test",
                "url": "https://studiotest-bim.it/servizi",
                "snippet": "Servizi BIM, Revit e MEP a Milano.",
                "company_name": "Studio Test BIM Srl",
                "domain": "studiotest-bim.it",
                "country": "Italy",
            }
        ]

    class _FakeResp:
        def __init__(self, valid: bool = True):
            self.ok = True
            self.status = "SUCCESS"
            payload = {
                "recommended_fit_band": "high_fit",
                "relationship_hypothesis": "potential_customer",
                "discipline_summary": "BIM & MEP engineering",
                "confidence": 0.85,
                "reasoning": "Explicit BIM and Revit services in Milan.",
                "missing_evidence_note": "Headcount not stated.",
            }
            self.content = json.dumps(payload) if valid else "{invalid"
            self.parsed_json = payload if valid else None
            self.input_tokens = 120
            self.output_tokens = 60

    class _FakeGW:
        def __init__(self, valid: bool = True):
            self.valid = valid

        def generate(self, req):
            return _FakeResp(valid=self.valid)

    d_auth = DiscoveryBudgetStore(db_path=db_path).create_authorization(
        run_id="run_orch_test",
        operator_id="qa_operator",
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        transport="openai_compatible",
        assessment_mode="HYBRID",
        max_authorized_micro_usd=50_000,
    )
    run_ok = orch.run(
        "scope_hyb_01",
        fetcher_funcs={"brave_job_search": _fake_brave},
        max_queries_budget=1,
        assessment_mode="HYBRID",
        analysis_provider="gemini",
        analysis_model="gemini-3.5-flash-lite",
        discovery_auth_id=d_auth.auth_id,
        gateway_override=_FakeGW(valid=True),
    )
    assert run_ok.status == "completed"
    cid = "cand:domain:studiotest-bim.it"
    hyb = orch.last_hybrid_assessments[cid]
    assert hyb["ai_status"] == "SUCCESS", f"Unexpected hyb={hyb}"
    assert hyb["requires_operator_review"] is True
    assert hyb["ai_assessment"]["recommended_fit_band"] == "high_fit"

    # Invalid JSON keeps deterministic local evaluation intact without crashing
    orch.run(
        "scope_hyb_01",
        fetcher_funcs={"brave_job_search": _fake_brave},
        max_queries_budget=1,
        assessment_mode="AI_ASSISTED",
        analysis_provider="gemini",
        analysis_model="gemini-3.5-flash-lite",
        discovery_auth_id=d_auth.auth_id,
        gateway_override=_FakeGW(valid=False),
    )
    bad = orch.last_hybrid_assessments[cid]
    assert bad["ai_status"] == "SCHEMA_INVALID"
    assert bad["local_score"] >= 40


def test_discovery_ui_hybrid_preview_and_fail_closed_live(tmp_path: Path):
    db_file = tmp_path / "ui_hybrid.db"
    with open_authenticated_test_client(db_file, role="operator") as sess:
        csrf_tok = sess.client.cookies.get("sales_csrf_token")

        # 1. Dry Run preview with HYBRID mode shows AI Est and makes zero network calls
        resp_prev = sess.client.post(
            "/sales/discovery/run",
            data={
                "csrf_token": csrf_tok,
                "country": "Italy",
                "category": "BIM Engineering",
                "query": "BIM",
                "is_preview": "1",
                "assessment_mode": "HYBRID",
                "analysis_provider": "gemini",
                "analysis_model": "gemini-3.5-flash-lite",
            },
            follow_redirects=True,
        )
        assert resp_prev.status_code == 200
        assert "Assessment: HYBRID" in resp_prev.text
        assert "No network calls made" in resp_prev.text

        # 2. Live execution in HYBRID mode without admission fails closed (never silently runs LOCAL)
        resp_live = sess.client.post(
            "/sales/discovery/run",
            data={
                "csrf_token": csrf_tok,
                "country": "Italy",
                "category": "BIM Engineering",
                "query": "BIM",
                "confirm_live": "1",
                "billing_confirmed": "true",
                "assessment_mode": "HYBRID",
                "analysis_provider": "cohere",
                "analysis_model": "command-r-08-2024",
            },
            follow_redirects=True,
        )
        assert resp_live.status_code == 200
        assert "BLOCKED" in resp_live.text
        assert "never silently substituting LOCAL" in resp_live.text
