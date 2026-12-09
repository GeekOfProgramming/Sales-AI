import sqlite3
import pytest

from sales_engine.discovery_v2.scope import DiscoveryRun, DiscoveryScope, DiscoveryScopeStore
from sales_engine.discovery_v2.strategy_profile import (
    DEFAULT_CLASSIFICATION_THRESHOLDS,
    DEFAULT_STRATEGY_ID,
    DEFAULT_STRATEGY_NAME,
    DEFAULT_STRATEGY_WEIGHTS,
    DEFAULT_TARGET_INDUSTRIES,
    DiscoveryStrategyProfile,
    DiscoveryStrategyStore,
    validate_strategy_profile,
)


def test_01_default_profile_exact_weights_and_idempotent_init(tmp_path):
    db_path = tmp_path / "strategy_test.db"
    scope_store = DiscoveryScopeStore(db_path=str(db_path))
    scope = DiscoveryScope(scope_name="Italy BIM Scope", markets=["Italy"], languages=["it"])
    scope_store.save_scope(scope)

    store = DiscoveryStrategyStore(db_path=str(db_path))
    p1 = store.ensure_default_profile(scope_id=scope.scope_id)
    p2 = store.ensure_default_profile(scope_id=scope.scope_id)

    assert p1.strategy_id == DEFAULT_STRATEGY_ID
    assert p1.strategy_name == DEFAULT_STRATEGY_NAME
    assert p1.version == 1
    assert p1.is_active is True
    assert p1.scope_id == scope.scope_id
    assert p1.weights == {
        "service_industry_relevance": 30,
        "bim_revit_digital_signals": 40,
        "commercial_opportunity": 20,
        "geographic_relevance": 0,
        "project_technical_capacity": 5,
        "business_contact_info": 5,
    }
    assert sum(p1.weights.values()) == 100
    assert p1.weights["geographic_relevance"] == 0
    assert p1.target_industries == DEFAULT_TARGET_INDUSTRIES
    assert p1.classification_thresholds == DEFAULT_CLASSIFICATION_THRESHOLDS
    assert p2.version == 1
    assert len(store.list_versions(DEFAULT_STRATEGY_ID)) == 1


@pytest.mark.parametrize("bad_weights", [
    {"service_industry_relevance": 30, "bim_revit_digital_signals": 40, "commercial_opportunity": 20, "geographic_relevance": 0, "project_technical_capacity": 5, "business_contact_info": 4},  # sum 99
    {"service_industry_relevance": 30, "bim_revit_digital_signals": 40, "commercial_opportunity": 20, "geographic_relevance": 0, "project_technical_capacity": 5},  # missing dimension
    {"service_industry_relevance": 30, "bim_revit_digital_signals": 40, "commercial_opportunity": 20, "geographic_relevance": -5, "project_technical_capacity": 10, "business_contact_info": 5},  # negative
    {"service_industry_relevance": 30.0, "bim_revit_digital_signals": 40, "commercial_opportunity": 20, "geographic_relevance": 0, "project_technical_capacity": 5, "business_contact_info": 5},  # float
    {"service_industry_relevance": True, "bim_revit_digital_signals": 40, "commercial_opportunity": 49, "geographic_relevance": 0, "project_technical_capacity": 5, "business_contact_info": 5},  # bool
])
def test_02_invalid_weights_and_thresholds_rejected_without_mutating_active(tmp_path, bad_weights):
    db_path = tmp_path / "strategy_val.db"
    store = DiscoveryStrategyStore(db_path=str(db_path))
    v1 = store.ensure_default_profile()

    with pytest.raises(ValueError):
        store.update_strategy(DEFAULT_STRATEGY_ID, {"weights": bad_weights}, updated_by="owner")

    # Invalid threshold gap rejected
    bad_thresh = {
        "excellent_fit": {"min": 80, "max": 100},
        "high_fit": {"min": 65, "max": 78},  # gap before 80
        "medium_fit": {"min": 40, "max": 64},
        "low_observed_fit": {"min": 0, "max": 39},
    }
    with pytest.raises(ValueError):
        store.update_strategy(DEFAULT_STRATEGY_ID, {"classification_thresholds": bad_thresh}, updated_by="owner")

    active = store.get_active_strategy()
    assert active.version == 1
    assert active.weights == DEFAULT_STRATEGY_WEIGHTS
    assert len(store.list_versions(DEFAULT_STRATEGY_ID)) == 1


def test_03_immutable_versioning_activation_and_scope_run_compatibility(tmp_path):
    db_path = tmp_path / "strategy_ver.db"
    # Pre-existing legacy scope_discovery_runs table without strategy_id/strategy_version
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("""
            CREATE TABLE scope_discovery_runs (
                run_id TEXT PRIMARY KEY,
                scope_id TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                markets_json TEXT NOT NULL,
                discovery_modes_json TEXT NOT NULL,
                sources_requested_json TEXT NOT NULL,
                sources_executed_json TEXT NOT NULL,
                results_found INTEGER DEFAULT 0,
                companies_created INTEGER DEFAULT 0,
                companies_updated INTEGER DEFAULT 0,
                errors_json TEXT NOT NULL DEFAULT '[]'
            );
        """)

    # Idempotent migration on legacy DiscoveryScopeStore
    scope_store = DiscoveryScopeStore(db_path=str(db_path))
    scope_store._init_db()
    scope = DiscoveryScope(scope_name="Veneto & Bolzano", markets=["Italy"], languages=["it", "de"])
    scope_store.save_scope(scope)

    store = DiscoveryStrategyStore(db_path=str(db_path))
    v1 = store.ensure_default_profile(scope_id=scope.scope_id)

    # Create v2 with zero geographic weight preserved and shifted weights summing to 100
    v2 = store.update_strategy(
        DEFAULT_STRATEGY_ID,
        {
            "weights": {
                "service_industry_relevance": 35,
                "bim_revit_digital_signals": 35,
                "commercial_opportunity": 20,
                "geographic_relevance": 0,
                "project_technical_capacity": 5,
                "business_contact_info": 5,
            },
            "negative_keywords": ["corso bim", "software reseller"],
        },
        updated_by="owner",
    )
    assert v2.version == 2
    assert v2.is_active is True

    # v1 remains immutable and inactive
    v1_hist = store.get_version(DEFAULT_STRATEGY_ID, 1)
    assert v1_hist.is_active is False
    assert v1_hist.weights["service_industry_relevance"] == 30

    # Re-activate v1 cleanly
    reactivated = store.activate_version(DEFAULT_STRATEGY_ID, 1, updated_by="owner")
    assert reactivated.version == 1 and reactivated.is_active is True
    assert store.get_version(DEFAULT_STRATEGY_ID, 2).is_active is False

    # DiscoveryRun can reference exact strategy_id & strategy_version
    run = DiscoveryRun(
        run_id="run_strat_1",
        scope_id=scope.scope_id,
        strategy_id=reactivated.strategy_id,
        strategy_version=reactivated.version,
    )
    scope_store.save_run(run)
    reloaded = scope_store.get_run("run_strat_1")
    assert reloaded.strategy_id == DEFAULT_STRATEGY_ID
    assert reloaded.strategy_version == 1
