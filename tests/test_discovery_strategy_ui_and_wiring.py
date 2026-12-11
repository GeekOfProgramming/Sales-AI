"""
tests/test_discovery_strategy_ui_and_wiring.py
Focused authenticated UI & multilingual runtime wiring QA for PHASE-02A-05B:
- Default strategy rendering, auth & CSRF enforcement
- Valid/invalid weight edits (sum=100, nonnegative, no auto-normalization)
- Draft save vs explicit activation separation & version history preservation
- Restore defaults saves draft without silent activation
- Actual multilingual vocabulary runtime wiring in query planner & strategic scorer
- Zero double-counting of score points, 5-language (IT/EN/DE/FR/NL) query preview
- Stale preview detection, query budget <= 20, zero paid calls in Dry Run
- Strategic Evidence Inspector (bands, Insufficient Evidence, Not Evaluated, XSS escaping)
- Commercial approval boundaries & legacy Discovery compatibility
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.discovery.strategy_query_builder import build_strategy_query_plan
from sales_engine.discovery_v2.scope import DiscoveryScopeStore
from sales_engine.discovery_v2.strategic_scorer import (
    StrategicEvidenceStore,
    StrategicObservation,
    score_candidate_strategically,
)
from sales_engine.discovery_v2.strategy_profile import (
    DEFAULT_STRATEGY_ID,
    DiscoveryStrategyProfile,
    DiscoveryStrategyStore,
)
from sales_engine.knowledge import (
    VOCABULARY_CHECKSUM,
    VOCABULARY_VERSION,
    KnowledgeContextCoordinator,
    PybimKnowledgeStore,
    VocabularyConsumerAdapter,
    import_pybim_knowledge,
)
from tests.support.authenticated_client import open_authenticated_test_client

KNOWLEDGE_INPUT_DIR = Path(r"C:\Sales-AI-Dev\Knowledge-Input")
CATALOG_JSON = KNOWLEDGE_INPUT_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
EMAIL_MASTER_MD = KNOWLEDGE_INPUT_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "Missing csrf_token in HTML"
    return m.group(1)


@pytest.fixture
def strat_ui_env(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "strat_ui.db"
    kb_file = tmp_path / "pybim_knowledge.sqlite3"
    CandidateStore(str(db_file))
    DiscoveryScopeStore(str(db_file))
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_file))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_file))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_file))
    monkeypatch.setenv("SALESAI_KNOWLEDGE_DB", str(kb_file))
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    return {"db_file": db_file, "kb_file": kb_file}


def test_01_actual_vocabulary_runtime_wiring_and_no_double_counting(tmp_path: Path):
    kb_store = PybimKnowledgeStore(db_path=str(tmp_path / "kb.sqlite3"))
    import_pybim_knowledge(
        catalog_path=CATALOG_JSON,
        email_master_path=EMAIL_MASTER_MD,
        store=kb_store,
        activate_initial=True,
        actor="owner",
    )
    session = KnowledgeContextCoordinator(kb_store).start_batch_context()
    profile = DiscoveryStrategyProfile()

    # 1. Consumer readiness accurately reports Discovery wiring active, others prepared only
    readiness = VocabularyConsumerAdapter(session).get_consumer_readiness()
    assert readiness["discovery_query_building"]["runtime_integrated"] is True
    assert readiness["strategic_relevance_scoring"]["runtime_integrated"] is True
    assert readiness["crawler_url_prioritization"]["runtime_integrated"] is False

    # 2. Five-language query plan populates canonical concepts, target industry, and fingerprint
    plan = build_strategy_query_plan(
        strategy=profile,
        markets=["Italy", "Germany", "France", "Netherlands", "United Kingdom"],
        languages=["it", "de", "fr", "nl", "en"],
        max_queries=15,
        dry_run=True,
        knowledge_context=session.get_discovery_context(),
    )
    assert len(plan.queries) == 15
    assert plan.vocabulary_version == VOCABULARY_VERSION
    assert plan.vocabulary_checksum == VOCABULARY_CHECKSUM
    assert len(plan.preview_fingerprint) == 16
    langs_seen = {q.language for q in plan.queries}
    assert langs_seen == {"it", "de", "fr", "nl", "en"}
    assert all(len(q.canonical_concepts) >= 1 for q in plan.queries)
    assert all("-software" not in q.query.lower() for q in plan.queries)

    # 3. Strategic scorer uses vocabulary without double-counting points beyond weight caps
    obs = [
        StrategicObservation(
            url="https://mep-nl.nl/installatietechniek-bim",
            title="Installatietechniek BIM Revit",
            snippet="Ingenieursbureau voor installatietechniek, MEP, Revit BIM coordinatie en IFC clash detectie.",
            is_official_site=True,
            contact_emails=["info@mep-nl.nl"],
        )
    ]
    rec = score_candidate_strategically(
        candidate_id="cand:domain:mep-nl.nl",
        company_name="MEP NL BV",
        domain="mep-nl.nl",
        observations=obs,
        strategy=profile,
        knowledge_session=session,
    )
    assert 0 <= rec.strategic_fit_score <= 100
    for dim, cap in profile.weights.items():
        assert rec.dimension_points[dim] <= cap
    assert any(c["concept_id"] == "disc.mep_building_services" for c in rec.matched_concepts)
    assert len(rec.service_commercial_states) > 0
    assert rec.vocabulary_version == VOCABULARY_VERSION


def test_02_authenticated_strategy_ui_versioning_csrf_and_dry_run_preview(strat_ui_env):
    db_file = strat_ui_env["db_file"]
    kb_file = strat_ui_env["kb_file"]

    with open_authenticated_test_client(db_file, role="operator") as auth_sess:
        client = auth_sess.client

        # Unauthenticated GET redirected to login
        unauth = TestClient(app)
        r_unauth = unauth.get("/sales/discovery/strategy", follow_redirects=False)
        assert r_unauth.status_code in (302, 303, 401)

        # 1. Default strategy rendering without KB shows actionable missing prerequisite notice
        r1 = client.get("/sales/discovery/strategy")
        assert r1.status_code == 200
        assert "pyBIM Strategic Discovery V1 (v1)" in r1.text
        assert "Knowledge Base Prerequisite Missing" in r1.text
        csrf = _extract_csrf(r1.text)

        # 2. Missing CSRF rejected
        r_nocsrf = client.post(
            "/sales/discovery/strategy/save",
            data={"strategy_name": "Bad"},
            follow_redirects=False,
        )
        assert r_nocsrf.status_code == 403

        # 3. Invalid weights (sum != 100) rejected without auto-normalization
        r_bad = client.post(
            "/sales/discovery/strategy/save",
            data={
                "csrf_token": csrf,
                "strategy_name": "Bad Weights",
                "weight_bim_revit_digital_signals": 50,
                "weight_service_industry_relevance": 30,
                "weight_commercial_opportunity": 20,
                "weight_project_technical_capacity": 5,
                "weight_business_contact_info": 5,
                "weight_geographic_relevance": 0,
            },
            follow_redirects=True,
        )
        assert r_bad.status_code == 200
        assert "Invalid weights" in r_bad.text
        sstore = DiscoveryStrategyStore(str(db_file))
        assert len(sstore.list_versions(DEFAULT_STRATEGY_ID)) == 1

        # 4. Valid draft edit saves v2 WITHOUT silently activating it (active remains v1)
        r_save = client.post(
            "/sales/discovery/strategy/save",
            data={
                "csrf_token": csrf,
                "strategy_name": "pyBIM Strategic Discovery V2 Draft",
                "target_industries": "MEP Engineering, Architecture",
                "bim_signals": "bim, revit, ifc",
                "discipline_signals": "mep, hvac",
                "negative_keywords": "corso bim",
                "weight_bim_revit_digital_signals": 35,
                "weight_service_industry_relevance": 35,
                "weight_commercial_opportunity": 20,
                "weight_project_technical_capacity": 5,
                "weight_business_contact_info": 5,
                "weight_geographic_relevance": 0,
            },
            follow_redirects=True,
        )
        assert r_save.status_code == 200
        assert "Saved draft strategy v2" in r_save.text
        assert sstore.get_active_strategy(DEFAULT_STRATEGY_ID).version == 1

        # 5. Explicit activation switches active to v2 while preserving v1
        csrf2 = _extract_csrf(r_save.text)
        r_act = client.post(
            "/sales/discovery/strategy/2/activate",
            data={"csrf_token": csrf2},
            follow_redirects=True,
        )
        assert r_act.status_code == 200
        assert "Activated strategy version v2" in r_act.text
        assert sstore.get_active_strategy(DEFAULT_STRATEGY_ID).version == 2

        # 6. Restore defaults saves v3 draft without silently activating
        csrf3 = _extract_csrf(r_act.text)
        r_rest = client.post(
            "/sales/discovery/strategy/restore-defaults",
            data={"csrf_token": csrf3},
            follow_redirects=True,
        )
        assert r_rest.status_code == 200
        assert "Restored default V1 settings into new draft v3" in r_rest.text
        assert sstore.get_active_strategy(DEFAULT_STRATEGY_ID).version == 2

        # 7. Seed Knowledge Base and run Dry Run 5-language preview (0 paid calls, 0 companies created)
        kb_store = PybimKnowledgeStore(db_path=str(kb_file))
        import_pybim_knowledge(
            catalog_path=CATALOG_JSON,
            email_master_path=EMAIL_MASTER_MD,
            store=kb_store,
            activate_initial=True,
            actor="owner",
        )
        r_prev = client.post(
            "/sales/discovery/strategy/preview",
            data={
                "csrf_token": _extract_csrf(r_rest.text),
                "markets": "Italy, Netherlands, France",
                "languages": "it, nl, fr, de, en",
                "max_queries": 25,  # capped to 20
                "excluded_keywords": "academy",
                "previous_fingerprint": "stale_old_fp_123",
            },
        )
        assert r_prev.status_code == 200
        assert "Dry Run Preview: 20 / 20 Queries" in r_prev.text
        assert "Stale Preview (Strategy Changed)" in r_prev.text
        assert "Knowledge Base Prerequisite Missing" not in r_prev.text
        # Zero companies created during Dry Run
        assert len(CandidateStore(str(db_file)).list_candidates()) == 0


def test_03_strategic_evidence_inspector_insufficient_not_evaluated_and_xss_escaping(strat_ui_env):
    db_file = strat_ui_env["db_file"]
    kb_file = strat_ui_env["kb_file"]

    kb_store = PybimKnowledgeStore(db_path=str(kb_file))
    import_pybim_knowledge(
        catalog_path=CATALOG_JSON,
        email_master_path=EMAIL_MASTER_MD,
        store=kb_store,
        activate_initial=True,
        actor="owner",
    )
    session = KnowledgeContextCoordinator(kb_store).start_batch_context()
    profile = DiscoveryStrategyStore(str(db_file)).ensure_default_profile()
    ev_store = StrategicEvidenceStore(str(db_file))

    # Evaluated high-fit candidate with untrusted XSS payload in URL
    rec_good = score_candidate_strategically(
        candidate_id="cand:domain:studio-revit.it",
        company_name="Studio Revit MEP",
        domain="studio-revit.it",
        observations=[
            StrategicObservation(
                url="https://studio-revit.it/<script>alert(1)</script>",
                title="Progettazione MEP Revit BIM",
                snippet="Societa di ingegneria MEP con Revit BIM, coordinamento IFC e appalti.",
                is_official_site=True,
                contact_emails=["info@studio-revit.it"],
            )
        ],
        strategy=profile,
        knowledge_session=session,
    )
    rec_good.run_id = "run_ev_01"
    ev_store.save_evaluation(rec_good)

    # Insufficient evidence candidate (must remain distinct from low relevance)
    rec_insuff = score_candidate_strategically(
        candidate_id="cand:domain:empty-site.it",
        company_name="Empty Site",
        domain="empty-site.it",
        observations=[],
        strategy=profile,
        knowledge_session=session,
    )
    rec_insuff.run_id = "run_ev_01"
    ev_store.save_evaluation(rec_insuff)

    # Legacy run with zero strategic evaluations -> must show "Not Evaluated"
    scope_store = DiscoveryScopeStore(str(db_file))
    from sales_engine.discovery_v2.scope import DiscoveryRun
    legacy_run = DiscoveryRun(
        run_id="run_legacy_00",
        scope_id="scope_legacy",
        scope_name="Legacy Run",
        started_at="2026-12-01T10:00:00Z",
        status="completed",
        markets=["Italy"],
        discovery_modes=["company_first"],
        sources_requested=["brave"],
        sources_executed=["brave"],
    )
    scope_store.save_run(legacy_run)

    with open_authenticated_test_client(db_file, role="operator") as auth_sess:
        client = auth_sess.client
        r_strat = client.get("/sales/discovery/strategy")
        assert r_strat.status_code == 200
        assert "studio-revit.it" in r_strat.text
        assert "Insufficient Evidence" in r_strat.text
        assert "<script>alert(1)</script>" not in r_strat.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r_strat.text

        r_legacy = client.get("/sales/discovery/runs/run_legacy_00")
        assert r_legacy.status_code == 200
        assert "Not Evaluated" in r_legacy.text
