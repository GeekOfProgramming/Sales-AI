"""
tests/test_pybim_knowledge_consumers.py
Focused offline QA for PHASE-02K-04 (Central Knowledge Consumer Integration):
- Active knowledge resolution & missing prerequisite fail-closed
- Single freshness check per batch, frozen context consistency, zero per-company fetches
- Partial source refresh fallback (last-known-good)
- Resume with original frozen context + current withdrawal safety enforcement
- New execution picks up newly activated approved version
- No automatic approval promotion, bounded compact consumer subsets (never full 62-service dump)
- Discovery strategy query builder, strategic scorer & StrategicEvidenceStore provenance persistence
- Legacy Discovery compatibility & side-effect-free Dry Run
- Research boundary integration preserving durable budget & approved fields
- Prepared contracts for PHASE-02D-02 (Qualification) & PHASE-02L (Multilingual Vocabulary)
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from sales_engine.discovery.strategy_query_builder import build_strategy_query_plan
from sales_engine.discovery_v2.strategic_scorer import (
    StrategicEvidenceStore,
    StrategicObservation,
    score_candidate_strategically,
)
from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from sales_engine.knowledge import (
    DEFAULT_KNOWLEDGE_ID,
    GitHubKnowledgeConnector,
    GitHubSourceConfig,
    KnowledgeContextCoordinator,
    KnowledgeMissingPrerequisiteError,
    PybimKnowledgeStore,
    PybimKnowledgeSyncService,
    PybimWebsiteVerifier,
    import_pybim_knowledge,
)
from sales_engine.research.company_analysis_service import (
    LEAD_REGISTER_13_FIELDS_SCHEMA,
    build_analysis_gateway,
    execute_company_analysis,
)
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore

def _resolve_knowledge_input_dir() -> Path:
    repo_root = Path(__file__).resolve().parent.parent
    for candidate in (
        repo_root.parent / "Knowledge-Input",
        Path(r"C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\Knowledge-Input"),
    ):
        if candidate.is_dir():
            return candidate
    return repo_root.parent / "Knowledge-Input"


KNOWLEDGE_INPUT_DIR = _resolve_knowledge_input_dir()
CATALOG_JSON = KNOWLEDGE_INPUT_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
EMAIL_MASTER_MD = KNOWLEDGE_INPUT_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"


def _seed_active_store(tmp_path: Path) -> PybimKnowledgeStore:
    store = PybimKnowledgeStore(db_path=str(tmp_path / "kb.sqlite3"))
    import_pybim_knowledge(
        catalog_path=CATALOG_JSON,
        email_master_path=EMAIL_MASTER_MD,
        store=store,
        activate_initial=True,
        actor="owner",
    )
    return store


def test_01_missing_prerequisite_and_never_loads_unapproved_proposed(tmp_path: Path):
    """Missing active knowledge fails closed; unapproved proposed snapshot is never silently loaded."""
    empty_store = PybimKnowledgeStore(db_path=str(tmp_path / "empty_kb.sqlite3"))
    coord = KnowledgeContextCoordinator(empty_store)
    with pytest.raises(KnowledgeMissingPrerequisiteError):
        coord.start_batch_context()

    # Import WITHOUT activating -> still proposed only -> must refuse
    import_pybim_knowledge(
        catalog_path=CATALOG_JSON,
        email_master_path=EMAIL_MASTER_MD,
        store=empty_store,
        activate_initial=False,
        actor="owner",
    )
    with pytest.raises(KnowledgeMissingPrerequisiteError):
        coord.start_batch_context()


def test_02_single_freshness_check_per_batch_and_partial_refresh_fallback(tmp_path: Path):
    """Checks freshness once per batch (0 per-company fetches) and falls back to last-known-good on partial refresh."""
    store = _seed_active_store(tmp_path)
    gh_calls = {"n": 0}

    def fail_gh_handler(_req: httpx.Request) -> httpx.Response:
        gh_calls["n"] += 1
        return httpx.Response(503, json={"message": "GitHub unavailable"})

    gh_conn = GitHubKnowledgeConnector(
        GitHubSourceConfig(),
        transport=httpx.MockTransport(fail_gh_handler),
    )
    web_ver = PybimWebsiteVerifier(
        transport=httpx.MockTransport(lambda _r: httpx.Response(503, text="down")),
    )
    sync_svc = PybimKnowledgeSyncService(store, github_connector=gh_conn, website_verifier=web_ver)
    coord = KnowledgeContextCoordinator(store, sync_service=sync_svc)

    # Batch start with allow_refresh=True -> attempts refresh once, falls back safely to active approved baseline
    session = coord.start_batch_context(allow_refresh=True, verify_live_website=False)
    assert session.freshness_status == "fallback_last_known_good"
    assert len(session.snapshot.services) == 62
    calls_after_start = gh_calls["n"]
    assert calls_after_start >= 1

    # Consuming contexts for 5 companies causes ZERO additional source fetches
    for _ in range(5):
        dctx = session.get_discovery_context()
        cctx = session.get_crawler_context()
        rctx = session.get_research_context(max_services=8)
        assert dctx["snapshot_id"] == session.frozen_ref.snapshot_id
        assert cctx.provenance.snapshot_id == session.frozen_ref.snapshot_id
        assert rctx.provenance.snapshot_id == session.frozen_ref.snapshot_id
        assert len(rctx.bounded_relevant_services) <= 8
        assert rctx.total_catalog_services == 62

    assert gh_calls["n"] == calls_after_start


def test_03_resume_preserves_original_ref_while_enforcing_current_withdrawals(tmp_path: Path):
    """
    Resume keeps original execution snapshot_id, while current explicit withdrawals
    still block withdrawn services. New executions pick up the newly activated snapshot.
    """
    store = _seed_active_store(tmp_path)
    coord = KnowledgeContextCoordinator(store)

    # Start Batch 1 on v1
    s1 = coord.start_batch_context()
    orig_ref = s1.frozen_ref
    first_ready = next(s.service_id for s in s1.snapshot.services if s.commercial_status == "user_confirmed_ready")

    # Stage & activate a v2 snapshot that removes `first_ready` -> approval revision marks it 'withdrawn'
    v2 = s1.snapshot.model_copy(
        update={
            "snapshot_id": "pybim_kb_v2_test",
            "parent_snapshot_id": s1.snapshot.snapshot_id,
            "lifecycle_state": "proposed",
            "snapshot_checksum": "a" * 64,
            "services": [s for s in s1.snapshot.services if s.service_id != first_ready],
        }
    )
    store.save_snapshot(v2, activate_if_first=False)
    rev2 = store.record_approval_revision(
        "pybim_kb_v2_test",
        actor="owner",
        reason="Withdraw service in v2",
        base_revision=s1.frozen_ref.approval_revision,
    )
    assert rev2.service_approvals[first_ready].approval_decision == "withdrawn"
    store.activate_version("pybim_kb_v2_test", actor="owner", reason="Promote v2", approval_revision=rev2.approval_revision)

    # Resume Batch 1 using orig_ref -> keeps original v1 snapshot_id, BUT blocks currently withdrawn service!
    resumed = coord.resume_with_frozen_ref(orig_ref)
    assert resumed.frozen_ref.snapshot_id == orig_ref.snapshot_id
    assert resumed.freshness_status == "frozen_historical"
    assert first_ready in resumed.get_withdrawn_service_ids()
    rctx = resumed.get_research_context(max_services=15)
    assert first_ready not in [s.service_id for s in rctx.bounded_relevant_services]
    assert first_ready in rctx.withdrawn_service_ids

    # Email context also excludes the withdrawn service
    ectx = resumed.get_email_context(market="IT")
    assert first_ready not in {s["service_id"] for s in ectx["eligible_services"]}
    assert ectx["outbound_language"] == "it"

    # New execution picks up v2, while Resume still retains v1
    s2 = coord.start_batch_context()
    assert s2.frozen_ref.snapshot_id == "pybim_kb_v2_test"
    assert coord.resume_with_frozen_ref(orig_ref).frozen_ref.snapshot_id == orig_ref.snapshot_id


def test_04_commercial_safety_boundaries_and_prepared_contracts(tmp_path: Path):
    """Preserves 34/18/10 states, never promotes conditional/catalogued/roadmap, exposes 02D-02 & 02L contracts."""
    store = _seed_active_store(tmp_path)
    coord = KnowledgeContextCoordinator(store)
    session = coord.start_batch_context()

    dctx = session.get_discovery_context()
    assert dctx["commercial_safety"]["ready_service_count"] == 34
    assert dctx["commercial_safety"]["conditional_service_count"] == 10
    assert dctx["commercial_safety"]["catalogued_service_count"] == 18
    assert dctx["approved_discovery_weights"]["bim_revit_digital_signals"] == 40
    assert dctx["approved_discovery_weights"]["service_industry_relevance"] == 30
    assert dctx["approved_discovery_weights"]["commercial_opportunity"] == 20
    assert dctx["approved_discovery_weights"]["geographic_relevance"] == 0

    rctx = session.get_research_context(query_terms=["scan", "automation"], max_services=12)
    assert len(rctx.bounded_relevant_services) <= 12
    for item in rctx.bounded_relevant_services:
        if item.commercial_state in ("conditional", "catalogued"):
            assert item.is_unconditional_offer is False

    # Prepared contracts for 02D-02 and 02L
    q_contract = session.get_qualification_contract()
    assert q_contract.implemented is False
    assert q_contract.approved_strategy_weights["bim_revit_digital_signals"] == 40
    assert q_contract.provenance.snapshot_id == session.frozen_ref.snapshot_id

    v_contract = session.get_vocabulary_extension_contract()
    assert v_contract.implemented is False
    assert set(v_contract.target_languages) >= {"it", "en", "de", "fr", "nl"}
    assert len(v_contract.service_family_seeds) == 6


def test_05_discovery_integration_provenance_and_legacy_compatibility(tmp_path: Path):
    """Discovery query planner, strategic scorer & store persist knowledge provenance while preserving legacy mode."""
    store = _seed_active_store(tmp_path)
    coord = KnowledgeContextCoordinator(store)
    session = coord.start_batch_context()
    dctx = session.get_discovery_context()
    profile = DiscoveryStrategyProfile()

    # 1. Dry Run query plan with knowledge context -> side-effect-free + provenance recorded
    plan = build_strategy_query_plan(
        strategy=profile,
        markets=["Italy"],
        languages=["it"],
        max_queries=4,
        dry_run=True,
        knowledge_context=dctx,
    )
    assert plan.dry_run is True
    assert plan.knowledge_provenance is not None
    assert plan.knowledge_provenance["snapshot_id"] == session.frozen_ref.snapshot_id

    # Legacy call without knowledge_context remains unchanged
    legacy_plan = build_strategy_query_plan(
        strategy=profile,
        markets=["Italy"],
        languages=["it"],
        max_queries=4,
        dry_run=True,
    )
    assert legacy_plan.knowledge_provenance is None
    assert [q.query for q in plan.queries] == [q.query for q in legacy_plan.queries]

    # 2. Strategic scorer + StrategicEvidenceStore additive persistence
    obs = [
        StrategicObservation(
            url="https://studio-mep.it/bim",
            title="Studio MEP Revit BIM",
            snippet="Progettazione impianti MEP in Revit BIM e coordinamento IFC",
            is_official_site=True,
        )
    ]
    rec_with_kb = score_candidate_strategically(
        candidate_id="cand:domain:studio-mep.it",
        company_name="Studio MEP Srl",
        domain="studio-mep.it",
        observations=obs,
        strategy=profile,
        knowledge_context=dctx,
    )
    rec_legacy = score_candidate_strategically(
        candidate_id="cand:domain:studio-mep.it",
        company_name="Studio MEP Srl",
        domain="studio-mep.it",
        observations=obs,
        strategy=profile,
    )
    # Weights and scores remain identical
    assert rec_with_kb.strategic_fit_score == rec_legacy.strategic_fit_score
    assert rec_with_kb.knowledge_provenance["snapshot_id"] == session.frozen_ref.snapshot_id
    assert len(rec_with_kb.relevant_service_ids) > 0

    ev_store = StrategicEvidenceStore(tmp_path / "ev.sqlite3")
    rec_with_kb.run_id = "run_02k04"
    saved = ev_store.save_evaluation(rec_with_kb)
    assert saved.knowledge_provenance["snapshot_id"] == session.frozen_ref.snapshot_id
    assert saved.relevant_service_ids == rec_with_kb.relevant_service_ids


def test_06_research_boundary_integration_preserves_budget_and_payload(tmp_path: Path, monkeypatch):
    """Research boundary records frozen KnowledgeRef without altering HTTP payload or bypassing durable budget."""
    monkeypatch.setenv("GEMINI_API_KEY", "k-02k04")
    kb_store = _seed_active_store(tmp_path)
    coord = KnowledgeContextCoordinator(kb_store)
    session = coord.start_batch_context()

    snap_store = ResearchSnapshotStore(db_path=tmp_path / "rc.sqlite3")
    from sales_engine.llm_gateway.provider_governance import ProviderAccountStore
    ProviderAccountStore(tmp_path / "rc.sqlite3").save_config(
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
    snap = snap_store.create_snapshot(
        candidate_id="cand:domain:mep-test.it",
        canonical_domain="mep-test.it",
        company_name="MEP Test Srl",
        research_status="complete",
        pages=[
            PageEvidence(
                evidence_id="ev_1",
                snapshot_id="snap_mep",
                requested_url="https://mep-test.it/about",
                resolved_url="https://mep-test.it/about",
                page_type="ABOUT_COMPANY",
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at="2026-12-11T12:00:00+00:00",
                title="About MEP Test",
                meta_description="",
                content_sha256="sha1",
                cleaned_text="MEP Test Srl provides Revit BIM MEP modeling in Milan.",
            )
        ],
    )

    valid_13 = {
        k: {
            "value": "MEP Test Srl" if k == "company_name" else "B" if k == "priority_level" else "Not Found",
            "source_url": "https://mep-test.it/about",
            "evidence_excerpt": "MEP Test Srl",
            "confidence": 0.9,
            "is_hypothesis": k in ("priority_level", "priority_rationale"),
        }
        for k in LEAD_REGISTER_13_FIELDS_SCHEMA["properties"].keys()
    }
    captured_payloads: List[Dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(valid_13)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 300},
            },
        )

    gw, _ = build_analysis_gateway(
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        api_key="k-02k04",
        transport=httpx.MockTransport(handler),
    )

    rec = execute_company_analysis(
        snapshot=snap,
        candidate_id="cand:domain:mep-test.it",
        snapshot_store=snap_store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        api_key="k-02k04",
        require_auth=False,
        gateway_override=gw,
        knowledge_session=session,
    )
    assert rec.status == "SUCCESS"
    assert f"KnowledgeRef: snapshot={session.frozen_ref.snapshot_id}" in rec.diagnostic_info
    assert "services=10/62" in rec.diagnostic_info
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["max_tokens"] == 2500
    # Durable budget reservation confirmed normally
    bstore = snap_store.get_budget_store()
    st = bstore.get_cycle_status(rec.cycle_id)
    assert st["confirmed_cost_micro_usd"] > 0
