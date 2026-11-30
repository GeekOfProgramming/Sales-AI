"""
tests/test_discovery_db_path_contract.py
Isolated contract and propagation tests for Discovery v2 database path resolution.
Zero operational DB access, zero live Discovery providers, zero network requests.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sales_engine.db_resolver import (
    _DEFAULT_REPO_ROOT,
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ProtectedDatabasePathError,
)
from sales_engine.discovery_v2.db_path import (
    DEFAULT_DISCOVERY_DB_STR,
    DiscoveryDbMode,
    resolve_discovery_db_path,
)


def test_legacy_p3_precedence_and_ignores_sales_outreach_db(tmp_path: Path) -> None:
    """LEGACY_P3 preserves SALESAI_DB_PATH > SALESAI_CANDIDATES_DB > default and ignores SALES_OUTREACH_DB."""
    outreach = str(tmp_path / "outreach.db")
    db_path = str(tmp_path / "salesai_db.db")
    cand_db = str(tmp_path / "candidates.db")

    # Only SALES_OUTREACH_DB set -> ignored in LEGACY_P3 (no silent switch from historical P-3)
    assert (
        resolve_discovery_db_path(env={"SALES_OUTREACH_DB": outreach})
        == DEFAULT_DISCOVERY_DB_STR
    )

    # SALESAI_DB_PATH wins over SALESAI_CANDIDATES_DB and SALES_OUTREACH_DB
    assert (
        resolve_discovery_db_path(
            env={
                "SALES_OUTREACH_DB": outreach,
                "SALESAI_DB_PATH": db_path,
                "SALESAI_CANDIDATES_DB": cand_db,
            }
        )
        == db_path
    )

    # Only SALESAI_CANDIDATES_DB set -> selected when include_candidates_env=True, ignored when False
    assert (
        resolve_discovery_db_path(
            env={"SALESAI_CANDIDATES_DB": cand_db},
            include_candidates_env=True,
        )
        == cand_db
    )
    assert (
        resolve_discovery_db_path(
            env={"SALESAI_CANDIDATES_DB": cand_db},
            include_candidates_env=False,
        )
        == DEFAULT_DISCOVERY_DB_STR
    )


def test_centralized_legacy_uses_p1_precedence(tmp_path: Path) -> None:
    """CENTRALIZED_LEGACY adopts centralized P-1 precedence via db_resolver."""
    outreach = tmp_path / "outreach.db"
    db_path = tmp_path / "salesai_db.db"

    resolved = resolve_discovery_db_path(
        mode=DiscoveryDbMode.CENTRALIZED_LEGACY,
        env={"SALES_OUTREACH_DB": str(outreach), "SALESAI_DB_PATH": str(db_path)},
    )
    assert resolved == str(outreach.resolve())


def test_explicit_db_path_overrides_env_across_all_modes(tmp_path: Path) -> None:
    """Explicit db_path overrides ambient environment variables (including invalid ones) in every mode."""
    explicit = tmp_path / "explicit.db"
    env_conflict = {
        "SALES_OUTREACH_DB": str(tmp_path / "env_a.db"),
        "SALESAI_DB_PATH": str(tmp_path / "env_b.db"),
        "SALESAI_CANDIDATES_DB": str(tmp_path / "env_c.db"),
    }
    env_invalid = {
        "SALES_OUTREACH_DB": "   ",
        "SALESAI_DB_PATH": "",
        "SALESAI_CANDIDATES_DB": "   ",
    }

    for env in (env_conflict, env_invalid):
        assert (
            resolve_discovery_db_path(str(explicit), mode=DiscoveryDbMode.LEGACY_P3, env=env)
            == str(explicit)
        )
        assert (
            resolve_discovery_db_path(explicit, mode=DiscoveryDbMode.CENTRALIZED_LEGACY, env=env)
            == str(explicit.resolve())
        )
        assert (
            resolve_discovery_db_path(explicit, mode=DiscoveryDbMode.CENTRALIZED_STRICT, env=env)
            == str(explicit.resolve())
        )


def test_centralized_strict_equivalent_vs_conflicting_and_operational_rejection(
    tmp_path: Path,
) -> None:
    """CENTRALIZED_STRICT accepts equivalent normalized paths and rejects conflicts/operational DBs."""
    canonical = (tmp_path / "shared.db").resolve()
    alt = str(canonical).replace("\\", "/")
    if os.name == "nt":
        alt = alt.lower()

    assert (
        resolve_discovery_db_path(
            mode=DiscoveryDbMode.CENTRALIZED_STRICT,
            env={"SALES_OUTREACH_DB": str(canonical), "SALESAI_DB_PATH": alt},
        )
        == str(canonical)
    )

    with pytest.raises(DatabaseConfigurationConflictError):
        resolve_discovery_db_path(
            mode=DiscoveryDbMode.CENTRALIZED_STRICT,
            env={
                "SALES_OUTREACH_DB": str(tmp_path / "a.db"),
                "SALESAI_DB_PATH": str(tmp_path / "b.db"),
            },
        )

    with pytest.raises(ProtectedDatabasePathError):
        resolve_discovery_db_path(
            _DEFAULT_REPO_ROOT / "data" / "sales_outreach.db",
            mode=DiscoveryDbMode.CENTRALIZED_STRICT,
        )


def test_relative_and_memory_semantics(tmp_path: Path) -> None:
    """Relative paths and :memory: work in LEGACY_P3/CENTRALIZED_LEGACY and follow STRICT rules."""
    assert (
        resolve_discovery_db_path("rel/custom.db", mode=DiscoveryDbMode.LEGACY_P3)
        == "rel/custom.db"
    )
    assert (
        resolve_discovery_db_path(":memory:", mode=DiscoveryDbMode.LEGACY_P3, allow_memory=True)
        == ":memory:"
    )
    assert (
        resolve_discovery_db_path(":memory:", mode=DiscoveryDbMode.CENTRALIZED_STRICT, allow_memory=True)
        == ":memory:"
    )
    with pytest.raises(DatabaseResolutionError):
        resolve_discovery_db_path("rel/custom.db", mode=DiscoveryDbMode.CENTRALIZED_STRICT)
    with pytest.raises(DatabaseResolutionError):
        resolve_discovery_db_path(":memory:", mode=DiscoveryDbMode.CENTRALIZED_STRICT, allow_memory=False)


@pytest.mark.parametrize(
    "bad_env",
    [
        {"SALESAI_DB_PATH": ""},
        {"SALESAI_DB_PATH": "", "SALESAI_CANDIDATES_DB": "C:/temp/valid_candidates.db"},
        {"SALESAI_CANDIDATES_DB": ""},
        {"SALESAI_DB_PATH": "   "},
        {"SALESAI_CANDIDATES_DB": "\t\n"},
    ],
)
def test_legacy_p3_rejects_selected_empty_or_whitespace_env_without_fallback(
    bad_env: dict[str, str],
) -> None:
    """Selected empty or whitespace env values fail closed without falling back to lower env or production."""
    with pytest.raises(DatabaseResolutionError):
        resolve_discovery_db_path(
            mode=DiscoveryDbMode.LEGACY_P3,
            env=bad_env,
            include_candidates_env=True,
        )


@pytest.mark.parametrize("ignored_val", ["", "   "])
def test_legacy_p3_ignores_invalid_lower_priority_when_higher_valid(
    tmp_path: Path, ignored_val: str
) -> None:
    """Valid SALESAI_DB_PATH is selected cleanly even when ignored SALESAI_CANDIDATES_DB is empty/whitespace."""
    valid_db = str(tmp_path / "primary_salesai.db")
    assert (
        resolve_discovery_db_path(
            mode=DiscoveryDbMode.LEGACY_P3,
            env={"SALESAI_DB_PATH": valid_db, "SALESAI_CANDIDATES_DB": ignored_val},
            include_candidates_env=True,
        )
        == valid_db
    )


def test_historical_downstream_selection_preserved_when_only_candidates_db_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When only SALESAI_CANDIDATES_DB is set, CandidateStore uses it while SourceRegistry keeps its independent selection."""
    from sales_engine.discovery_v2.bridges import Phase9AuthorityBridge
    from sales_engine.discovery_v2.run import get_cli_services
    from sales_engine.discovery_v2.scope import DiscoveryRunner, run_discovery
    from sales_engine.discovery_v2.source_registry import SourceRegistry

    cand_db = str(tmp_path / "candidates_only.db")
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", cand_db)

    # SourceRegistry and Phase9AuthorityBridge ignore SALESAI_CANDIDATES_DB historically
    with (
        patch.object(SourceRegistry, "_load_configs"),
        patch.object(SourceRegistry, "_init_health_db"),
    ):
        reg = SourceRegistry()
        assert reg.db_path == DEFAULT_DISCOVERY_DB_STR

    bridge = Phase9AuthorityBridge()
    assert bridge.db_path == DEFAULT_DISCOVERY_DB_STR

    # get_cli_services selects cand_db for CandidateStore & Phase9AuthorityBridge, calls SourceRegistry() independently
    fake_store = MagicMock()
    fake_store.db_path = cand_db
    with (
        patch("sales_engine.discovery_v2.run.CandidateStore", return_value=fake_store) as mock_cand,
        patch("sales_engine.discovery_v2.run.SourceRegistry") as mock_reg_cls,
        patch("sales_engine.discovery_v2.bridges.Phase9AuthorityBridge") as mock_bridge_cls,
        patch("sales_engine.discovery_v2.run.CompanyClassifier"),
        patch("sales_engine.discovery_v2.run.DiscoveryEngineV2"),
        patch("sales_engine.discovery_v2.run.Phase10ConsoleBridge"),
    ):
        get_cli_services()
        mock_cand.assert_called_once_with(db_path=cand_db)
        mock_reg_cls.assert_called_once_with()
        mock_bridge_cls.assert_called_once_with(db_path=cand_db)

    # run_discovery propagates cand_db to DiscoveryScopeStore & CandidateStore; DiscoveryRunner keeps SourceRegistry()
    with (
        patch("sales_engine.discovery_v2.scope.DiscoveryScopeStore") as mock_scope_store,
        patch("sales_engine.discovery_v2.scope.CandidateStore", return_value=fake_store) as mock_cand,
        patch("sales_engine.discovery_v2.scope.SourceRegistry") as mock_reg_cls,
        patch("sales_engine.discovery_v2.scope.DiscoveryEngineV2"),
        patch.object(DiscoveryRunner, "run", return_value=MagicMock()),
    ):
        run_discovery(scope_id="scp_test")
        mock_scope_store.assert_called_once_with(db_path=cand_db)
        mock_cand.assert_called_once_with(db_path=cand_db)
        mock_reg_cls.assert_called_once_with()


def test_explicit_orchestration_db_path_preserves_independent_source_registry_and_injected_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit orchestration db_path does not redirect default SourceRegistry; explicit SourceRegistry injection preserved."""
    from sales_engine.discovery_v2.run import get_cli_services
    from sales_engine.discovery_v2.scope import DiscoveryRunner

    explicit_db = str(tmp_path / "explicit_orch.db")
    env_reg_db = str(tmp_path / "registry_env.db")
    monkeypatch.setenv("SALESAI_DB_PATH", env_reg_db)

    fake_store = MagicMock()
    fake_store.db_path = explicit_db
    with (
        patch("sales_engine.discovery_v2.run.CandidateStore", return_value=fake_store) as mock_cand,
        patch("sales_engine.discovery_v2.run.SourceRegistry") as mock_reg_cls,
        patch("sales_engine.discovery_v2.bridges.Phase9AuthorityBridge") as mock_bridge_cls,
        patch("sales_engine.discovery_v2.run.CompanyClassifier"),
        patch("sales_engine.discovery_v2.run.DiscoveryEngineV2"),
        patch("sales_engine.discovery_v2.run.Phase10ConsoleBridge"),
    ):
        get_cli_services(db_path=explicit_db)
        mock_cand.assert_called_once_with(db_path=explicit_db)
        mock_reg_cls.assert_called_once_with()
        mock_bridge_cls.assert_called_once_with(db_path=explicit_db)

    # Explicitly injected SourceRegistry instance is preserved verbatim without instantiating a new one
    custom_reg = MagicMock()
    with (
        patch("sales_engine.discovery_v2.scope.SourceRegistry") as mock_scope_reg_cls,
        patch("sales_engine.discovery_v2.scope.DiscoveryEngineV2"),
    ):
        runner = DiscoveryRunner(
            scope_store=MagicMock(),
            candidate_store=fake_store,
            source_registry=custom_reg,
        )
        assert runner.registry is custom_reg
        mock_scope_reg_cls.assert_not_called()


def test_invalid_env_aborts_before_sqlite_initialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Selected empty or whitespace env fails closed BEFORE SourceRegistry, Bridge, or run_discovery opens SQLite."""
    from sales_engine.discovery_v2.bridges import Phase9AuthorityBridge
    from sales_engine.discovery_v2.run import get_cli_services
    from sales_engine.discovery_v2.scope import run_discovery
    from sales_engine.discovery_v2.source_registry import SourceRegistry

    for bad in ("", "   "):
        monkeypatch.setenv("SALESAI_DB_PATH", bad)
        with (
            patch("sales_engine.discovery_v2.source_registry.sqlite3.connect") as mock_reg_sql,
            patch.object(SourceRegistry, "_init_health_db") as mock_init_health,
            patch("sales_engine.discovery_v2.bridges.sqlite3.connect") as mock_br_sql,
            patch("sales_engine.discovery_v2.scope.sqlite3.connect") as mock_scope_sql,
            patch("sales_engine.candidates.candidate_store.sqlite3.connect") as mock_cand_sql,
        ):
            with pytest.raises(DatabaseResolutionError):
                SourceRegistry()
            with pytest.raises(DatabaseResolutionError):
                Phase9AuthorityBridge()
            with pytest.raises(DatabaseResolutionError):
                get_cli_services()
            with pytest.raises(DatabaseResolutionError):
                run_discovery(scope_id="scp_unused")

            mock_reg_sql.assert_not_called()
            mock_init_health.assert_not_called()
            mock_br_sql.assert_not_called()
            mock_scope_sql.assert_not_called()
            mock_cand_sql.assert_not_called()


def test_discovery_allow_memory_and_explicit_empty_rejection(tmp_path: Path) -> None:
    """Enforce allow_memory=False and reject explicit ''/'   ' while keeping None env resolution."""
    for mode in (
        DiscoveryDbMode.LEGACY_P3,
        DiscoveryDbMode.CENTRALIZED_LEGACY,
        DiscoveryDbMode.CENTRALIZED_STRICT,
    ):
        for bad_explicit in ("", "   "):
            with pytest.raises(DatabaseResolutionError):
                resolve_discovery_db_path(
                    bad_explicit,
                    mode=mode,
                    env={"SALESAI_DB_PATH": str(tmp_path / "fallback.db")},
                )
        for mem_val in (":memory:", ":MEMORY:"):
            assert resolve_discovery_db_path(mem_val, mode=mode, allow_memory=True) == ":memory:"
            with pytest.raises(DatabaseResolutionError):
                resolve_discovery_db_path(mem_val, mode=mode, allow_memory=False)
            env_key = "SALESAI_DB_PATH" if mode is DiscoveryDbMode.LEGACY_P3 else "SALES_OUTREACH_DB"
            assert resolve_discovery_db_path(mode=mode, env={env_key: mem_val}, allow_memory=True) == ":memory:"
            with pytest.raises(DatabaseResolutionError):
                resolve_discovery_db_path(mode=mode, env={env_key: mem_val}, allow_memory=False)

    # Lower-priority :memory: stays ignored in LEGACY_P3 when SALESAI_DB_PATH is valid
    valid = str(tmp_path / "valid_p3.db")
    assert (
        resolve_discovery_db_path(
            None,
            mode=DiscoveryDbMode.LEGACY_P3,
            env={"SALESAI_DB_PATH": valid, "SALESAI_CANDIDATES_DB": ":memory:"},
            allow_memory=False,
        )
        == valid
    )


def test_standalone_discovery_runner_centralized_classifier_composition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Regression check (QA-01B4A): standalone DiscoveryRunner without an injected engine
    must propagate centralized DB composition (including classifier/suppression authority),
    matching an explicitly injected centralized DiscoveryEngineV2.
    """
    from sales_engine.candidates.candidate_store import CandidateStore
    from sales_engine.candidates.classifier import CompanyClassifier
    from sales_engine.discovery_v2.bridges import Phase9AuthorityBridge
    from sales_engine.discovery_v2.discovery_engine import DiscoveryEngineV2
    from sales_engine.discovery_v2.scope import DiscoveryRunner, DiscoveryScopeStore
    from sales_engine.discovery_v2.source_registry import SourceRegistry

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    canonical_db = (tmp_path / "standalone_runner_centralized.db").resolve()

    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(canonical_db))

    scope_store = DiscoveryScopeStore(db_path=str(canonical_db))
    cand_store = CandidateStore(db_path=str(canonical_db))
    registry = SourceRegistry(
        sources_path=tmp_path / "canon_sources.yaml",
        db_path=str(canonical_db),
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    authority_bridge = Phase9AuthorityBridge(
        db_path=str(canonical_db),
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    injected_engine = DiscoveryEngineV2(
        candidate_store=cand_store,
        classifier=CompanyClassifier(suppression_store=authority_bridge),
        source_registry=registry,
    )
    injected_runner = DiscoveryRunner(
        scope_store=scope_store,
        candidate_store=cand_store,
        source_registry=registry,
        engine=injected_engine,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(injected_runner.engine.classifier.db_path).resolve() == canonical_db
    assert Path(injected_runner.engine.classifier.suppression_store.db_path).resolve() == canonical_db

    standalone_runner = DiscoveryRunner(
        scope_store=scope_store,
        candidate_store=cand_store,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(standalone_runner.registry.db_path).resolve() == canonical_db
    assert Path(standalone_runner.engine.classifier.db_path).resolve() == canonical_db
    assert (
        Path(standalone_runner.engine.classifier.suppression_store.db_path).resolve()
        == canonical_db
    )


def test_standalone_discovery_runner_uses_canonical_suppression_and_exclusion_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Standalone centralized DiscoveryRunner uses canonical SQLite suppression and exclusion
    state, rejects post-init env/CWD drift, never creates data/sales_outreach.db, and
    fails closed on missing/incompatible suppression schemas.
    """
    from sales_engine.candidates.candidate_store import CandidateStore
    from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore, ExclusionReason
    from sales_engine.candidates.models import (
        CandidateCompany,
        DiscoveryStatus,
        MarketEvidence,
        QualificationOutcome,
    )
    from sales_engine.discovery_v2.bridges import SuppressionLookupError
    from sales_engine.discovery_v2.scope import DiscoveryRunner, DiscoveryScope, DiscoveryScopeStore
    from sales_engine.discovery_v2.source_registry import SourceConfig, SourceRegistry
    from sales_engine.sending.review_store import ReviewStore
    from sales_engine.sending.suppression_store import SuppressionStore

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    work_cwd = tmp_path / "isolated_cwd"
    drift_cwd = tmp_path / "drift_cwd"
    work_cwd.mkdir()
    drift_cwd.mkdir()
    monkeypatch.chdir(work_cwd)

    canonical_db = (tmp_path / "canonical_supp.db").resolve()
    alt_db = (tmp_path / "alternative_supp.db").resolve()

    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(canonical_db))

    # Canonical DB: suppresses suppressed-canon.example + email optout@mixed-canon.example;
    # actively excludes excluded-canon.example.
    canon_rev = ReviewStore(db_path=str(canonical_db))
    canon_supp = SuppressionStore(canon_rev)
    canon_supp.add_suppression(
        email="dnc@suppressed-canon.example",
        reason="opt_out",
        company_domain="suppressed-canon.example",
    )
    canon_supp.add_suppression(
        email="optout@mixed-canon.example",
        reason="opt_out",
        company_domain=None,
    )
    scope_store = DiscoveryScopeStore(db_path=str(canonical_db))
    cand_store = CandidateStore(db_path=str(canonical_db))
    excl_store = ExcludedCompaniesStore(db_path=str(canonical_db))
    excl_store.exclude_company(
        company_name="Excluded Canon Srl",
        canonical_domain="excluded-canon.example",
        exclusion_reason=ExclusionReason.NOT_TARGET,
    )
    scope = scope_store.save_scope(
        DiscoveryScope(
            scope_name="Canonical Centralized Scope",
            markets=["Italy"],
            source_ids=["mock_src"],
            discovery_modes=["company_first"],
        )
    )
    registry = SourceRegistry(
        sources_path=tmp_path / "canon_sources.yaml",
        db_path=str(canonical_db),
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    registry.register_source(
        SourceConfig(
            id="mock_src",
            name="Mock Src",
            type="search_engine",
            enabled=True,
            requires_api_key=False,
        )
    )

    # Alternative DB: deliberately omits suppressed-canon.example and suppresses only-alt.example
    alt_rev = ReviewStore(db_path=str(alt_db))
    alt_supp = SuppressionStore(alt_rev)
    alt_supp.add_suppression(
        email="dnc@only-alt.example",
        reason="opt_out",
        company_domain="only-alt.example",
    )

    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(canonical_db))

    runner = DiscoveryRunner(
        scope_store=scope_store,
        candidate_store=cand_store,
        source_registry=registry,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert not (work_cwd / "data" / "sales_outreach.db").exists()

    # Post-construction env & CWD drift must not redirect pinned classifier/suppression or store
    monkeypatch.setenv("SALES_OUTREACH_DB", str(alt_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(alt_db))
    monkeypatch.chdir(drift_cwd)

    strong_evidence = [
        MarketEvidence(
            evidence_id="ev_canon_1",
            candidate_id="cand_canon",
            category="service",
            signal_type="bim_leadership",
            text="ISO 19650 BIM Manager and Revit API digital delivery on rail infrastructure",
        ),
        MarketEvidence(
            evidence_id="ev_canon_2",
            candidate_id="cand_canon",
            category="job",
            signal_type="active_hiring",
            text="Actively hiring BIM Coordinator for ongoing hospital infrastructure project",
        ),
    ]

    run = runner.run(
        scope.scope_id,
        fetcher_funcs={
            "mock_src": lambda _q: [
                {"company_name": "Excluded Canon Srl", "domain": "excluded-canon.example", "country": "Italy"},
                {"company_name": "Suppressed Canon Srl", "domain": "suppressed-canon.example", "country": "Italy"},
                {"company_name": "Only Alt Srl", "domain": "only-alt.example", "country": "Italy"},
                {"company_name": "Mixed Canon Srl", "domain": "mixed-canon.example", "country": "Italy"},
            ]
        },
    )
    assert run.status == "completed"
    assert not (work_cwd / "data" / "sales_outreach.db").exists()
    assert not (drift_cwd / "data" / "sales_outreach.db").exists()

    excl_cand = cand_store.get_by_domain("excluded-canon.example")
    assert excl_cand is not None
    assert excl_cand.status == DiscoveryStatus.rejected
    assert excl_cand.cold_outreach_allowed is False

    suppressed_cand = cand_store.get_by_domain("suppressed-canon.example")
    assert suppressed_cand is not None
    suppressed_cand.employee_size_hint = "300+"
    suppressed_cand.company_types = ["general_contractor"]
    res_suppressed = runner.engine.classifier.qualify(suppressed_cand, evidence=strong_evidence)
    assert res_suppressed.outcome == QualificationOutcome.suppressed
    assert res_suppressed.cold_outreach_allowed is False

    alt_only_cand = cand_store.get_by_domain("only-alt.example")
    assert alt_only_cand is not None
    alt_only_cand.employee_size_hint = "300+"
    alt_only_cand.project_scale_hint = "rail infrastructure"
    alt_only_cand.company_types = ["general_contractor"]
    res_alt_only = runner.engine.classifier.qualify(alt_only_cand, evidence=strong_evidence)
    assert res_alt_only.outcome == QualificationOutcome.qualified_for_enrichment
    assert res_alt_only.cold_outreach_allowed is True

    # Email-only suppression stays scoped to email, leaving domain/sibling addresses eligible
    bridge = runner.engine.classifier.suppression_store
    assert bridge.is_email_suppressed("optout@mixed-canon.example") is True
    assert bridge.is_email_suppressed("other@mixed-canon.example") is False
    assert bridge.is_domain_suppressed("mixed-canon.example") is False

    # Missing suppression_list table fails closed under centralized standalone runner
    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    no_supp_db = (tmp_path / "missing_supp_schema.db").resolve()
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(no_supp_db))
    missing_runner = DiscoveryRunner(
        scope_store=DiscoveryScopeStore(db_path=str(no_supp_db)),
        candidate_store=CandidateStore(db_path=str(no_supp_db)),
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with pytest.raises(SuppressionLookupError):
        missing_runner.engine.classifier.qualify(
            CandidateCompany(
                candidate_id="cand_missing_supp",
                company_name="No Schema Srl",
                company_domain="noschema.example",
                canonical_domain="noschema.example",
            ),
            evidence=strong_evidence,
        )


def test_centralized_discovery_runner_injected_and_direct_engine_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Centralized DiscoveryRunner & DiscoveryEngineV2 validate injected engines/classifiers,
    enforce protected_roots, reject conflicts, and preserve legacy defaults.
    """
    from sales_engine.candidates.candidate_store import CandidateStore
    from sales_engine.candidates.classifier import CompanyClassifier
    from sales_engine.discovery_v2.bridges import Phase9AuthorityBridge
    from sales_engine.discovery_v2.discovery_engine import DiscoveryEngineV2
    from sales_engine.discovery_v2.scope import DiscoveryRunner, DiscoveryScopeStore
    from sales_engine.discovery_v2.source_registry import SourceRegistry

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    op_db = (fake_op_data / "sales_outreach.db").resolve()
    db_a = (tmp_path / "direct_a.db").resolve()
    db_b = (tmp_path / "direct_b.db").resolve()

    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    monkeypatch.delenv("SALESAI_CANDIDATES_DB", raising=False)

    scope_a = DiscoveryScopeStore(db_path=str(db_a))
    cand_a = CandidateStore(db_path=str(db_a))
    cand_b = CandidateStore(db_path=str(db_b))

    # 1. Direct centralized DiscoveryEngineV2 aligns store, registry, classifier, and bridge
    direct_engine = DiscoveryEngineV2(
        candidate_store=cand_a,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(direct_engine.registry.db_path).resolve() == db_a
    assert Path(direct_engine.classifier.db_path).resolve() == db_a
    assert Path(direct_engine.classifier.suppression_store.db_path).resolve() == db_a

    # 2. Injected engine with wrong store, legacy/wrong classifier, or conflicting alias fails closed
    wrong_store_engine = DiscoveryEngineV2(
        candidate_store=cand_b,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with pytest.raises(DatabaseConfigurationConflictError):
        DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_a,
            engine=wrong_store_engine,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    legacy_unaligned_engine = DiscoveryEngineV2(candidate_store=cand_a)
    with pytest.raises(DatabaseConfigurationConflictError):
        DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_a,
            engine=legacy_unaligned_engine,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    wrong_reg_engine = DiscoveryEngineV2(
        candidate_store=cand_a,
        classifier=CompanyClassifier(
            suppression_store=Phase9AuthorityBridge(
                db_path=str(db_a),
                db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        ),
        source_registry=SourceRegistry(db_path=str(db_b)),
    )
    with pytest.raises(DatabaseConfigurationConflictError):
        DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_a,
            engine=wrong_reg_engine,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    with pytest.raises(DatabaseConfigurationConflictError):
        DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_a,
            engine=direct_engine,
            discovery_engine=wrong_store_engine,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    unverifiable_clf = CompanyClassifier(suppression_store=MagicMock(spec=[]))
    with pytest.raises(DatabaseResolutionError):
        DiscoveryEngineV2(
            candidate_store=cand_a,
            classifier=unverifiable_clf,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    # Matching canonical path with legacy/non-fail-closed or mismatched-mode bridge fails closed
    from sales_engine.sending.review_store import ReviewStore
    from sales_engine.sending.suppression_store import SuppressionStore

    same_path_legacy_bridge = Phase9AuthorityBridge(db_path=str(db_a))
    same_path_legacy_clf = CompanyClassifier(suppression_store=same_path_legacy_bridge)
    with pytest.raises(DatabaseConfigurationConflictError):
        DiscoveryEngineV2(
            candidate_store=cand_a,
            classifier=same_path_legacy_clf,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    same_path_legacy_engine = DiscoveryEngineV2(
        candidate_store=cand_a,
        classifier=same_path_legacy_clf,
        source_registry=SourceRegistry(db_path=str(db_a)),
    )
    with pytest.raises(DatabaseConfigurationConflictError):
        DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_a,
            engine=same_path_legacy_engine,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    raw_supp_clf = CompanyClassifier(suppression_store=SuppressionStore(ReviewStore(db_path=str(db_a))))
    with pytest.raises(DatabaseConfigurationConflictError):
        DiscoveryEngineV2(
            candidate_store=cand_a,
            classifier=raw_supp_clf,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    mismatched_mode_clf = CompanyClassifier(
        suppression_store=Phase9AuthorityBridge(
            db_path=str(db_a),
            db_mode=DiscoveryDbMode.CENTRALIZED_LEGACY,
            protected_roots=[fake_op_data],
        )
    )
    with pytest.raises(DatabaseConfigurationConflictError):
        DiscoveryEngineV2(
            candidate_store=cand_a,
            classifier=mismatched_mode_clf,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    # Valid centralized classifier wrapping SuppressionStore (via CompanyClassifier(db_mode=...)) is accepted
    valid_wrapped_clf = CompanyClassifier(
        suppression_store=SuppressionStore(ReviewStore(db_path=str(db_a))),
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    compatible_runner = DiscoveryRunner(
        scope_store=scope_a,
        candidate_store=cand_a,
        engine=DiscoveryEngineV2(
            candidate_store=cand_a,
            classifier=valid_wrapped_clf,
            source_registry=SourceRegistry(
                db_path=str(db_a),
                db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            ),
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        ),
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(compatible_runner.engine.classifier.db_path).resolve() == db_a

    # 3. Protected roots enforced across DiscoveryEngineV2 and standalone DiscoveryRunner
    fake_op_cand = MagicMock()
    fake_op_cand.db_path = str(op_db)
    with pytest.raises(ProtectedDatabasePathError):
        DiscoveryEngineV2(
            candidate_store=fake_op_cand,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    monkeypatch.setenv("SALESAI_DB_PATH", str(op_db))
    with pytest.raises(ProtectedDatabasePathError):
        DiscoveryEngineV2(candidate_store=cand_a, protected_roots=[fake_op_data])
    with pytest.raises(ProtectedDatabasePathError):
        DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_a,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    # 4. Legacy default direct DiscoveryEngineV2 remains backward-compatible
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_a))
    legacy_direct = DiscoveryEngineV2(candidate_store=cand_a)
    assert legacy_direct.registry.db_path == DEFAULT_DISCOVERY_DB_STR
    assert legacy_direct.classifier.db_path == DEFAULT_DISCOVERY_DB_STR


def test_run_discovery_convenience_centralized_composition_and_storage_separation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    run_discovery convenience entrypoint preserves centralized composition down to
    DiscoveryEngineV2/CompanyClassifier/Phase9AuthorityBridge and keeps research cache separate.
    """
    from sales_engine.candidates.candidate_store import CandidateStore
    from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore, ExclusionReason
    from sales_engine.candidates.models import DiscoveryStatus
    from sales_engine.discovery_v2.scope import DiscoveryScope, DiscoveryScopeStore, run_discovery
    from sales_engine.discovery_v2.source_registry import SourceConfig, SourceRegistry
    from sales_engine.sending.review_store import ReviewStore
    from sales_engine.sending.suppression_store import SuppressionStore

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    primary_db = (tmp_path / "run_disc_primary.db").resolve()
    research_cache_db = (tmp_path / "separate_research_cache.sqlite3").resolve()
    work_cwd = tmp_path / "run_disc_cwd"
    work_cwd.mkdir()
    monkeypatch.chdir(work_cwd)

    ReviewStore(db_path=str(primary_db))
    SuppressionStore(ReviewStore(db_path=str(primary_db))).add_suppression(
        email="dnc@blocked-run-disc.example",
        reason="opt_out",
        company_domain="blocked-run-disc.example",
    )
    ExcludedCompaniesStore(db_path=str(primary_db)).exclude_company(
        company_name="Excluded RunDisc Srl",
        canonical_domain="excluded-run-disc.example",
        exclusion_reason=ExclusionReason.NOT_TARGET,
    )
    scope_store = DiscoveryScopeStore(db_path=str(primary_db))
    cand_store = CandidateStore(db_path=str(primary_db))
    saved_scope = scope_store.save_scope(
        DiscoveryScope(
            scope_name="Run Discovery Integration Scope",
            markets=["Italy"],
            source_ids=["mock_disc_src"],
            discovery_modes=["company_first"],
        )
    )

    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(primary_db))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(research_cache_db))

    mock_src_cfg = SourceConfig(
        id="mock_disc_src",
        name="Mock Discovery",
        type="search_engine",
        enabled=True,
        requires_api_key=False,
    )

    def _mock_load_configs(self):
        self.sources = {"mock_disc_src": mock_src_cfg}
        self.markets = {}

    observed_runners: list[object] = []
    from sales_engine.discovery_v2 import scope as scope_mod

    orig_run = scope_mod.DiscoveryRunner.run

    def _spy_real_run(self, *args, **kwargs):
        observed_runners.append(self)
        return orig_run(self, *args, **kwargs)

    with (
        patch.object(SourceRegistry, "_load_configs", _mock_load_configs),
        patch.object(scope_mod.DiscoveryRunner, "run", _spy_real_run),
    ):
        run = run_discovery(
            scope_id=saved_scope.scope_id,
            fetcher_funcs={
                "mock_disc_src": lambda _q: [
                    {"company_name": "Excluded RunDisc Srl", "domain": "excluded-run-disc.example", "country": "Italy"},
                    {"company_name": "Allowed RunDisc Srl", "domain": "allowed-run-disc.example", "country": "Italy"},
                ]
            },
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    assert run.status == "completed"
    assert len(observed_runners) == 1
    real_runner = observed_runners[0]
    assert Path(real_runner.engine.classifier.db_path).resolve() == primary_db
    assert Path(real_runner.engine.classifier.suppression_store.db_path).resolve() == primary_db
    assert not (work_cwd / "data" / "sales_outreach.db").exists()
    assert not research_cache_db.exists()

    excl_cand = cand_store.get_by_domain("excluded-run-disc.example")
    allowed_cand = cand_store.get_by_domain("allowed-run-disc.example")
    assert excl_cand is not None and excl_cand.status == DiscoveryStatus.rejected
    assert allowed_cand is not None and allowed_cand.status == DiscoveryStatus.discovered
