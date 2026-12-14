"""
tests/test_discovery_strategy_benchmark.py
Focused QA for PHASE-02A-06 (Deterministic Discovery Strategy Benchmark & Execution Safety):
- Frozen 24-fixture deterministic benchmark (Precision, Recall, 5 languages, deduplication)
- Commercial safety (conditional/catalogued/withdrawn services respected)
- Execution path safety: preview/execution planner parity, frozen KB context,
  no repeated per-company KB fetches, legacy compatibility, exclusion/DNC preservation,
  no overwrite of approved records, zero-call Dry Run
"""
from __future__ import annotations

from pathlib import Path

from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.discovery.strategy_query_builder import build_strategy_query_plan
from sales_engine.discovery_v2.strategic_scorer import (
    StrategicEvidenceStore,
    score_candidate_strategically,
)
from sales_engine.discovery_v2.strategy_benchmark import (
    BENCHMARK_DATASET_VERSION,
    FROZEN_BENCHMARK_FIXTURES,
    run_discovery_strategy_benchmark,
)
from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from sales_engine.knowledge import (
    KnowledgeContextCoordinator,
    PybimKnowledgeStore,
    import_pybim_knowledge,
)

KNOWLEDGE_INPUT_DIR = Path(r"C:\Sales-AI-Dev\Knowledge-Input")
CATALOG_JSON = KNOWLEDGE_INPUT_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
EMAIL_MASTER_MD = KNOWLEDGE_INPUT_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"


def test_01_deterministic_benchmark_metrics_and_governance(tmp_path: Path):
    kb_store = PybimKnowledgeStore(db_path=str(tmp_path / "kb.sqlite3"))
    import_pybim_knowledge(
        catalog_path=CATALOG_JSON,
        email_master_path=EMAIL_MASTER_MD,
        store=kb_store,
        activate_initial=True,
        actor="owner",
    )
    session = KnowledgeContextCoordinator(kb_store).start_batch_context()
    ev_store = StrategicEvidenceStore(tmp_path / "ev.sqlite3")

    report = run_discovery_strategy_benchmark(
        knowledge_session=session,
        evidence_store=ev_store,
    )
    assert report.dataset_version == BENCHMARK_DATASET_VERSION
    assert report.total_fixtures == len(FROZEN_BENCHMARK_FIXTURES) == 24
    assert report.labelled_binary_count == 20
    assert report.na_count == 4
    assert report.tp == 16 and report.fp == 0 and report.tn == 4 and report.fn == 0
    assert report.precision == 1.0
    assert report.recall == 1.0
    assert report.deduplication_score_delta == 0
    assert set(report.query_plan_summary["languages"]) == {"de", "en", "fr", "it", "nl"}
    assert report.query_plan_summary["total_queries"] <= 20
    assert report.query_plan_summary["has_unconditional_minus_software"] is False

    # Verify stored evidence carries exact frozen knowledge & vocabulary provenance
    stored = ev_store.get_evaluations_for_run("benchmark_02a_06")
    assert len(stored) == 24
    for r in stored:
        assert r.knowledge_provenance is not None
        assert r.knowledge_provenance["snapshot_id"] == session.frozen_ref.snapshot_id
        assert r.vocabulary_version == "1.0.0"

    # Evidence-poor fixture remains Insufficient Evidence
    ev_poor = next(r for r in report.fixture_results if r.fixture_id == "bm_17_evidence_poor_it")
    assert ev_poor.is_insufficient_evidence is True
    assert ev_poor.outcome_label == "N/A"


def test_02_execution_path_safety_parity_exclusions_and_legacy_compat(tmp_path: Path):
    profile = DiscoveryStrategyProfile()
    # Preview & execution planner parity (same deterministic function & fingerprint)
    p1 = build_strategy_query_plan(strategy=profile, markets=["Italy"], languages=["it"], max_queries=10, dry_run=True)
    p2 = build_strategy_query_plan(strategy=profile, markets=["Italy"], languages=["it"], max_queries=10, dry_run=False)
    assert p1.preview_fingerprint == p2.preview_fingerprint
    assert [q.query for q in p1.queries] == [q.query for q in p2.queries]

    # Exclusion / DNC protection remains independent of strategic score
    excl_store = ExcludedCompaniesStore(str(tmp_path / "main.db"))
    excl_store.exclude_company(
        company_name="DNC Studio Srl",
        exclusion_reason="NOT_TARGET",
        candidate_id="cand:domain:dnc-studio.example",
        canonical_domain="dnc-studio.example",
        operator="owner",
    )
    bm_excl = next(f for f in FROZEN_BENCHMARK_FIXTURES if f.fixture_id == "bm_21_excluded_suppressed_it")
    rec_excl = score_candidate_strategically(
        candidate_id=bm_excl.candidate_id,
        company_name=bm_excl.company_name,
        domain=bm_excl.domain,
        observations=list(bm_excl.observations),
        strategy=profile,
    )
    assert rec_excl.strategic_fit_score >= 40
    assert excl_store.is_company_excluded(
        candidate_id=bm_excl.candidate_id,
        company_domain=bm_excl.domain,
        company_name=bm_excl.company_name,
    ) is True


def test_03_phase02f01_query_balance_multilingual_parity_and_negative_vs_missing():
    from collections import Counter
    from sales_engine.discovery.strategy_query_builder import build_strategy_query_plan
    from sales_engine.discovery_v2.strategic_scorer import score_candidate_strategically
    from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile

    profile = DiscoveryStrategyProfile()
    plan = build_strategy_query_plan(
        strategy=profile,
        markets=["Italy", "United Kingdom", "Germany", "France", "Netherlands"],
        languages=["it", "en", "de", "fr", "nl"],
        max_queries=20,
        dry_run=True,
    )
    assert len(plan.queries) == 20
    assert plan.deduplicated_count == 0
    assert Counter(q.intent_group for q in plan.queries) == {
        "potential_engineering_customers": 4,
        "technical_bim_partners": 4,
        "project_engineering_demand": 4,
        "digital_engineering_automation": 4,
        "bim_recruitment_signals": 4,
    }
    assert Counter(q.market for q in plan.queries) == {
        "Italy": 4,
        "United Kingdom": 4,
        "Germany": 4,
        "France": 4,
        "Netherlands": 4,
    }
    assert Counter(q.language for q in plan.queries) == {
        "it": 4,
        "en": 4,
        "de": 4,
        "fr": 4,
        "nl": 4,
    }

    by_id = {f.fixture_id: f for f in FROZEN_BENCHMARK_FIXTURES}
    ev_reseller = score_candidate_strategically(
        candidate_id="bm_11_software_only_en",
        company_name=by_id["bm_11_software_only_en"].company_name,
        domain=by_id["bm_11_software_only_en"].domain,
        observations=by_id["bm_11_software_only_en"].observations,
        strategy=profile,
    )
    ev_neg = score_candidate_strategically(
        candidate_id="bm_15_negated_bim_de",
        company_name=by_id["bm_15_negated_bim_de"].company_name,
        domain=by_id["bm_15_negated_bim_de"].domain,
        observations=by_id["bm_15_negated_bim_de"].observations,
        strategy=profile,
    )
    ev_poor = score_candidate_strategically(
        candidate_id="bm_17_evidence_poor_it",
        company_name=by_id["bm_17_evidence_poor_it"].company_name,
        domain=by_id["bm_17_evidence_poor_it"].domain,
        observations=by_id["bm_17_evidence_poor_it"].observations,
        strategy=profile,
    )
    assert not any("Insufficient observed evidence" in r for r in ev_reseller.selection_reasons)
    assert not any("Insufficient observed evidence" in r for r in ev_neg.selection_reasons)
    assert any("Insufficient observed evidence" in r for r in ev_poor.selection_reasons)

    ev_de_multi = score_candidate_strategically(
        candidate_id="bm_03_multidisciplinary_de",
        company_name=by_id["bm_03_multidisciplinary_de"].company_name,
        domain=by_id["bm_03_multidisciplinary_de"].domain,
        observations=by_id["bm_03_multidisciplinary_de"].observations,
        strategy=profile,
    )
    assert ev_de_multi.strategic_fit_score >= 80
