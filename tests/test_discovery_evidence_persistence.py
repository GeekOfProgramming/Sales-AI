import sqlite3
import pytest

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.discovery.strategy_query_builder import build_strategy_query_plan
from sales_engine.discovery_v2.scope import (
    DiscoveryRunner,
    DiscoveryScope,
    DiscoveryScopeStore,
    preview_discovery_plan,
)
from sales_engine.discovery_v2.source_registry import SourceConfig, SourceRegistry
from sales_engine.discovery_v2.strategic_scorer import (
    StrategicEvidenceRecord,
    StrategicEvidenceStore,
    StrategicObservation,
    score_candidate_strategically,
)
from sales_engine.discovery_v2.strategy_profile import (
    DiscoveryStrategyProfile,
    DiscoveryStrategyStore,
)


def _setup_runner(tmp_path, *, excluded_keywords=None, markets=None, languages=None):
    db_path = str(tmp_path / "disc_05a.db")
    scope_store = DiscoveryScopeStore(db_path=db_path)
    cand_store = CandidateStore(db_path=db_path)
    reg = SourceRegistry(config_path=str(tmp_path / "sources.json"), db_path=db_path)

    reg.register_source(
        SourceConfig(
            id="mock_brave",
            name="Mock Brave",
            type="search_engine",
            enabled=True,
            countries=["Italy", "Germany", "France", "United Kingdom"],
            discovery_mode=["company_first"],
            max_results_per_run=50,
        )
    )
    scope = DiscoveryScope(
        scope_id="scope_05a",
        scope_name="Phase 02A-05A Test Scope",
        markets=markets or ["Italy"],
        languages=languages or ["it"],
        source_ids=["mock_brave"],
        discovery_modes=["company_first"],
        excluded_keywords=excluded_keywords or [],
        max_results=20,
        enabled=True,
    )
    scope_store.save_scope(scope)
    strat_store = DiscoveryStrategyStore(db_path=db_path)
    strat = strat_store.ensure_default_profile(scope_id="scope_05a")
    runner = DiscoveryRunner(
        scope_store=scope_store,
        candidate_store=cand_store,
        source_registry=reg,
    )
    return db_path, scope_store, cand_store, strat_store, strat, reg, scope, runner


def test_01_query_quality_no_unconditional_software_exclusion_and_multilingual_negatives():
    strat = DiscoveryStrategyProfile()
    plan_it = build_strategy_query_plan(strategy=strat, markets=["IT"], languages=["it"], max_queries=5)
    plan_de = build_strategy_query_plan(strategy=strat, markets=["DE"], languages=["de"], max_queries=5)
    plan_en = build_strategy_query_plan(strategy=strat, markets=["UK"], languages=["en"], max_queries=5)
    plan_fr = build_strategy_query_plan(strategy=strat, markets=["FR"], languages=["fr"], max_queries=5)

    for plan in (plan_it, plan_de, plan_en, plan_fr):
        assert len(plan.queries) == 5
        for q in plan.queries:
            assert "-software" not in q.query.lower()

    # Language-aware optional negatives on recruitment/training-prone queries
    it_text = " ".join(q.query.lower() for q in plan_it.queries)
    de_text = " ".join(q.query.lower() for q in plan_de.queries)
    en_text = " ".join(q.query.lower() for q in plan_en.queries)
    fr_text = " ".join(q.query.lower() for q in plan_fr.queries)

    assert "-corso" in it_text or "-universita" in it_text
    assert "-kurs" in de_text or "-schulung" in de_text
    assert "-course" in en_text or "-tutorial" in en_text
    assert "-formation" in fr_text or "-cours" in fr_text

    # Hard exclusions from scope.excluded_keywords are always preserved
    plan_hard = build_strategy_query_plan(
        strategy=strat,
        markets=["IT"],
        languages=["it"],
        excluded_keywords=["agenzia interinale"],
        max_queries=3,
        include_optional_negatives=False,
    )
    assert all('-"agenzia interinale"' in q.query.lower() for q in plan_hard.queries)
    assert all("-corso" not in q.query.lower() for q in plan_hard.queries)


def test_02_hybrid_engineering_training_and_software_engineering_retained():
    strat = DiscoveryStrategyProfile()
    # Hybrid engineering + training firm remains company, not training_or_academic
    hybrid_training = score_candidate_strategically(
        candidate_id="cand:hybrid_train",
        company_name="Studio Alfa Engineering & BIM Academy",
        domain="studioalfa.it",
        observations=[
            StrategicObservation(
                url="https://studioalfa.it/servizi",
                title="Societa di ingegneria MEP e formazione BIM Revit",
                snippet="Progettazione impianti HVAC, coordinamento BIM, consulenza e corsi Revit aziendali.",
                domain="studioalfa.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert hybrid_training.entity_type == "company"
    assert "unrelated" not in hybrid_training.relationship_hypotheses
    assert "potential_customer" in hybrid_training.relationship_hypotheses

    # Software-related engineering firm (Revit API / plugins) remains discoverable & high-value
    sw_eng = score_candidate_strategically(
        candidate_id="cand:sw_eng",
        company_name="Beta Digital BIM Automation S.r.l.",
        domain="betadigitalbim.it",
        observations=[
            StrategicObservation(
                url="https://betadigitalbim.it/",
                title="Sviluppo plugin Revit API, Dynamo e progettazione BIM",
                snippet="Servizi di ingegneria digitale, automazione Revit con Python/C#, software BIM su misura e coordinamento.",
                domain="betadigitalbim.it",
                is_official_site=True,
            )
        ],
        strategy=strat,
    )
    assert sw_eng.entity_type == "company"
    assert sw_eng.strategic_fit_score >= 50
    assert "technical_partner" in sw_eng.relationship_hypotheses


def test_03_evidence_persistence_idempotent_richer_preserved_and_historical_kept(tmp_path):
    db_path = str(tmp_path / "ev_store.db")
    store = StrategicEvidenceStore(db_path=db_path)

    # Idempotent re-init on existing DB
    store2 = StrategicEvidenceStore(db_path=db_path)
    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(discovery_strategic_evidence)").fetchall()}
    assert {
        "run_id",
        "candidate_id",
        "canonical_domain",
        "strategy_id",
        "strategy_version",
        "query_texts_json",
        "intent_groups_json",
        "observations_json",
        "dimension_points_json",
        "strategic_fit_score",
        "evidence_confidence",
        "evidence_coverage",
        "evaluated_at",
    }.issubset(cols)

    rich_obs = [
        StrategicObservation(
            url="https://acme-eng.it/bim",
            title="ACME Engineering - Progettazione MEP & BIM Revit",
            snippet="Progettazione impianti HVAC, coordinamento BIM, Dynamo, Revit API, info@acme-eng.it",
            domain="acme-eng.it",
            is_official_site=True,
        )
    ]
    weak_obs = [
        StrategicObservation(
            url="https://acme-eng.it/contact",
            title="ACME Engineering",
            snippet="Contatti.",
            domain="acme-eng.it",
            is_official_site=True,
        )
    ]

    strat = DiscoveryStrategyProfile()
    ev_rich = score_candidate_strategically(
        candidate_id="cand:acme",
        company_name="ACME Engineering",
        domain="acme-eng.it",
        observations=rich_obs,
        strategy=strat,
    )
    ev_rich.run_id = "run_1"
    ev_rich.canonical_domain = "acme-eng.it"
    ev_rich.query_texts = ["q1"]
    ev_rich.intent_groups = ["potential_engineering_customers"]
    ev_rich.observations_payload = [{"url": rich_obs[0].url, "title": rich_obs[0].title, "snippet": rich_obs[0].snippet}]
    ev_rich.evaluated_at = "2026-12-09T10:00:00+00:00"
    store.save_evaluation(ev_rich)

    # Same run_id + candidate_id with weaker evidence must NOT overwrite richer evidence
    ev_weak = score_candidate_strategically(
        candidate_id="cand:acme",
        company_name="ACME Engineering",
        domain="acme-eng.it",
        observations=weak_obs,
        strategy=strat,
    )
    ev_weak.run_id = "run_1"
    ev_weak.canonical_domain = "acme-eng.it"
    ev_weak.query_texts = ["q2"]
    ev_weak.intent_groups = ["technical_bim_partners"]
    ev_weak.observations_payload = [{"url": weak_obs[0].url, "title": weak_obs[0].title, "snippet": weak_obs[0].snippet}]
    ev_weak.evaluated_at = "2026-12-09T10:01:00+00:00"
    returned = store2.save_evaluation(ev_weak)

    assert returned.strategic_fit_score == ev_rich.strategic_fit_score
    assert returned.observations_payload[0]["url"] == "https://acme-eng.it/bim"

    # Separate run_id with updated strategy version preserves historical evaluation
    ev_v2 = StrategicEvidenceRecord(**{**ev_weak.__dict__, "run_id": "run_2", "strategy_version": 2})
    store2.save_evaluation(ev_v2)

    cand_history = store2.get_evaluations_for_candidate("cand:acme")
    assert len(cand_history) == 2
    assert {(r.run_id, r.strategy_version) for r in cand_history} == {("run_1", 1), ("run_2", 2)}


def test_04_runner_aggregates_dedups_and_persists_partial_runs(tmp_path):
    db_path, scope_store, cand_store, strat_store, strat, reg, scope, runner = _setup_runner(
        tmp_path,
        excluded_keywords=["forbidden_agency"],
    )

    call_count = {"n": 0}

    def flaky_fetcher(q_str: str):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return [
                {
                    "company_name": "Studio Gamma Ingegneria",
                    "domain": "https://www.studiogamma.it/chi-siamo",
                    "description": "Progettazione MEP, HVAC, Revit BIM coordination",
                    "evidence_url": "https://www.studiogamma.it/chi-siamo",
                    "country": "Italy",
                },
                {
                    "company_name": "Studio Gamma Ingegneria",
                    "domain": "studiogamma.it",
                    "description": "Progettazione MEP, HVAC, Revit BIM coordination",
                    "evidence_url": "https://www.studiogamma.it/chi-siamo",
                    "country": "Italy",
                },
                {
                    "company_name": "Agenzia Excluded",
                    "domain": "excluded-ag.it",
                    "description": "forbidden_agency recruitment",
                    "country": "Italy",
                },
            ]
        if call_count["n"] == 2:
            return [
                {
                    "company_name": "Studio Gamma Ingegneria S.r.l.",
                    "domain": "studiogamma.it",
                    "description": "Automazione Dynamo, Revit API e BIM management",
                    "evidence_url": "https://www.studiogamma.it/bim-automation",
                    "country": "Italy",
                }
            ]
        raise RuntimeError("Simulated partial search failure on query 3")

    run = runner.run(
        scope_id="scope_05a",
        fetcher_funcs={"mock_brave": flaky_fetcher},
        max_queries_budget=4,
    )

    assert call_count["n"] == 3
    assert any("Simulated partial search failure" in err for err in run.errors)
    # Only one canonical candidate record created for studiogamma.it; excluded keyword skipped
    assert run.companies_created == 1
    assert run.companies_updated == 2
    gamma = cand_store.get_by_domain("studiogamma.it")
    assert gamma is not None
    assert gamma.candidate_id == "cand:domain:studiogamma.it"
    assert gamma.company_domain == "studiogamma.it"
    assert cand_store.get_by_domain("excluded-ag.it") is None

    # Partial run still persisted aggregated & deduplicated StrategicEvidenceRecord
    ev_store = StrategicEvidenceStore(db_path=db_path)
    run_evs = ev_store.get_evaluations_for_run(run.run_id)
    assert len(run_evs) == 1
    ev = run_evs[0]
    assert ev.run_id == run.run_id
    assert ev.strategy_id == strat.strategy_id
    assert ev.strategy_version == strat.version
    assert ev.canonical_domain == "studiogamma.it"
    assert len(ev.observations_payload) == 2
    assert len(ev.query_texts) == 2
    assert len(ev.intent_groups) >= 1
    assert ev.strategic_fit_score >= 50


def test_05_dry_run_preview_and_paid_execution_budget_parity(tmp_path):
    db_path, scope_store, cand_store, strat_store, strat, reg, scope, runner = _setup_runner(tmp_path)

    preview = preview_discovery_plan(scope, registry=reg, strategy=strat, max_queries_budget=3)
    dry_run = runner.run(scope_id="scope_05a", dry_run=True, max_queries_budget=3)

    assert preview["strategy_query_plan"]["query_count"] == len(runner.last_query_plan.queries) == 3
    assert preview["strategy_query_plan"]["queries"] == [q.query for q in runner.last_query_plan.queries]
    assert dry_run.status == "completed"
    assert dry_run.results_found == 0
    assert StrategicEvidenceStore(db_path=db_path).get_evaluations_for_run(dry_run.run_id) == []

    executed_queries = []

    def counting_fetcher(q_str: str):
        executed_queries.append(q_str)
        return []

    paid_run = runner.run(
        scope_id="scope_05a",
        fetcher_funcs={"mock_brave": counting_fetcher},
        dry_run=False,
        max_queries_budget=3,
    )
    assert paid_run.status == "completed"
    assert len(executed_queries) == 3
    assert executed_queries == preview["strategy_query_plan"]["queries"]
