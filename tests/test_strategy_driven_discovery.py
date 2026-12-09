import pytest

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.discovery.strategy_query_builder import (
    QUERY_INTENT_GROUPS,
    build_strategy_query_plan,
)
from sales_engine.discovery_v2.scope import (
    DiscoveryRunner,
    DiscoveryScope,
    DiscoveryScopeStore,
)
from sales_engine.discovery_v2.source_registry import SourceConfig, SourceRegistry
from sales_engine.discovery_v2.strategic_scorer import (
    StrategicObservation,
    score_candidate_strategically,
)
from sales_engine.discovery_v2.strategy_profile import (
    DEFAULT_STRATEGY_ID,
    DiscoveryStrategyProfile,
    DiscoveryStrategyStore,
)


def test_01_scorer_hardening_insufficient_hybrid_and_recruitment():
    strat = DiscoveryStrategyProfile()

    # 1. Insufficient evidence must remain distinct from 'unrelated'
    empty = score_candidate_strategically(
        candidate_id="cand:empty",
        company_name="Unknown Co",
        domain="unknownco.it",
        observations=[],
        strategy=strat,
    )
    assert empty.industry_classification == "Unknown"
    assert "unrelated" not in empty.relationship_hypotheses

    # 2. Hybrid software reseller + engineering company is NOT auto-rejected
    hybrid = score_candidate_strategically(
        candidate_id="cand:hybrid",
        company_name="TecnoBIM & CAD Engineering S.r.l.",
        domain="tecnobim.it",
        observations=[
            StrategicObservation(
                url="https://tecnobim.it/",
                title="Societa di ingegneria, progettazione impianti MEP & Rivenditore Autodesk",
                snippet="Progettazione impianti HVAC, BIM coordination, Revit MEP e vendita licenze Autodesk.",
                domain="tecnobim.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert hybrid.entity_type == "hybrid_engineering_reseller"
    assert "unrelated" not in hybrid.relationship_hypotheses
    assert "potential_customer" in hybrid.relationship_hypotheses
    assert hybrid.strategic_fit_score >= 60

    # 3. BIM recruitment & capability must NOT be treated as proven outsourcing demand
    rec = score_candidate_strategically(
        candidate_id="cand:recruit",
        company_name="Studio Architettura Moderno",
        domain="studiomoderno.it",
        observations=[
            StrategicObservation(
                url="https://studiomoderno.it/careers",
                title="Studio di Architettura — Lavora con noi BIM Coordinator",
                snippet="Progettazione architettonica, Revit, Dynamo, ricerca BIM Specialist.",
                domain="studiomoderno.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert rec.dimension_points["commercial_opportunity"] < strat.weights["commercial_opportunity"]
    assert any("not proven outsourcing" in r for r in rec.selection_reasons)


def test_02_multilingual_query_plan_diversity_dedup_and_budget():
    strat = DiscoveryStrategyProfile()

    # Italian, German, and English plans with strict budget cap
    plan_it = build_strategy_query_plan(strategy=strat, markets=["Italy"], languages=["it"], max_queries=6, dry_run=True)
    plan_de = build_strategy_query_plan(strategy=strat, markets=["Germany"], languages=["de"], max_queries=5, dry_run=True)
    plan_en = build_strategy_query_plan(strategy=strat, markets=["United Kingdom"], languages=["en"], max_queries=5, dry_run=True)

    assert len(plan_it.queries) == 6
    assert len(plan_de.queries) == 5
    assert len(plan_en.queries) == 5

    # Distinct intent groups covered
    assert len({q.intent_group for q in plan_it.queries}) >= 4
    assert len({q.intent_group for q in plan_de.queries}) == 5
    assert len({q.intent_group for q in plan_en.queries}) == 5

    # Exact market/language preservation
    assert all(q.market == "Italy" and q.language == "it" and q.country_code == "IT" for q in plan_it.queries)
    assert all(q.market == "Germany" and q.language == "de" and q.country_code == "DE" for q in plan_de.queries)
    assert all(q.market == "United Kingdom" and q.language == "en" and q.country_code == "GB" for q in plan_en.queries)

    # Zero duplicate query strings
    assert len({q.query for q in plan_it.queries}) == len(plan_it.queries)


def test_03_discovery_runner_dry_run_version_binding_and_mocked_execution(tmp_path):
    db_path = tmp_path / "runner_strategy.db"
    reg = SourceRegistry(config_path=str(tmp_path / "sources.json"), db_path=str(db_path))
    reg.register_source(
        SourceConfig(
            id="mock_brave",
            name="mock_brave",
            type="search_engine",
            countries=["Italy", "Germany"],
            discovery_mode=["company_first"],
            enabled=True,
            max_results_per_run=25,
        )
    )

    scope_store = DiscoveryScopeStore(db_path=str(db_path))
    scope = DiscoveryScope(
        scope_name="Italy BIM Strategy",
        discovery_modes=["company_first"],
        markets=["Italy"],
        languages=["it"],
        source_ids=["mock_brave"],
        max_results=20,
    )
    scope_store.save_scope(scope)

    strat_store = DiscoveryStrategyStore(db_path=str(db_path))
    v1 = strat_store.ensure_default_profile(scope_id=scope.scope_id)

    cand_store = CandidateStore(db_path=str(db_path))
    runner = DiscoveryRunner(
        scope_store=scope_store,
        candidate_store=cand_store,
        source_registry=reg,
    )

    # 1. Dry Run produces deterministic query plan with 0 fetcher calls
    called_queries = []
    dry_run = runner.run(
        scope.scope_id,
        fetcher_funcs={"mock_brave": lambda q: called_queries.append(q) or []},
        dry_run=True,
        max_queries_budget=4,
    )
    assert dry_run.status == "completed"
    assert len(called_queries) == 0
    assert len(runner.last_query_plan.queries) == 4
    assert dry_run.strategy_id == DEFAULT_STRATEGY_ID
    assert dry_run.strategy_version == 1

    # 2. Live-mocked run freezes v1 even if strategy is updated to v2 mid-run
    def _mock_fetcher(q: str):
        called_queries.append(q)
        if len(called_queries) == 1:
            # Mutate active strategy to v2 mid-run; running search must retain v1
            strat_store.update_strategy(
                DEFAULT_STRATEGY_ID,
                {
                    "weights": {
                        "service_industry_relevance": 25,
                        "bim_revit_digital_signals": 45,
                        "commercial_opportunity": 20,
                        "geographic_relevance": 0,
                        "project_technical_capacity": 5,
                        "business_contact_info": 5,
                    }
                },
                updated_by="owner",
            )
            return [
                {
                    "company_name": "Studio Impianti Alpha S.r.l.",
                    "domain": "impalpha.it",
                    "country": "Italy",
                    "city": "Padova",
                    "raw_title": "Studio Impianti Alpha — Progettazione Impianti MEP & Revit MEP",
                    "raw_snippet": "Coordinamento BIM, IFC, ISO 19650, appalti.",
                }
            ]
        return []

    run_live = runner.run(
        scope.scope_id,
        fetcher_funcs={"mock_brave": _mock_fetcher},
        strategy_id=DEFAULT_STRATEGY_ID,
        strategy_version=1,
        max_queries_budget=3,
    )
    assert run_live.status == "completed"
    assert len(called_queries) <= 3  # Strictly bounded by max_queries_budget
    assert run_live.strategy_version == 1
    assert run_live.companies_created == 1
    assert len(runner.last_strategic_evaluations) == 1
    ev = next(iter(runner.last_strategic_evaluations.values()))
    assert ev.strategy_version == 1
    assert ev.strategic_fit_score >= 70
