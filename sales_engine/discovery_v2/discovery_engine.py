"""
Discovery Engine V2 for SalesAI Phase 10.

Coordinates multi-source candidate discovery across four modes:
1. job_first (real job signals)
2. company_first (registries, directories, direct web)
3. project_tender_first (projects, public tenders)
4. manual_seed (curated manual lists)

Guarantees:
- Strict NO FAKE JOBS rule: only real job evidence creates StructuredJob records.
  Company-first, tender-first, and manual seeds never create StructuredJob.
- Company identity deduplication: canonical domain-driven. Different domains = separate companies.
  No fuzzy merging by name alone.
- Partial failure resilience: errors in one source do not discard results from other sources.
- Repeated discovery idempotency: deterministic runs do not duplicate companies or observations.
- Absolute Zero-Send guarantee: Discovery never triggers or executes email sends.
- Persistent runs and source health: all runs and source health metrics stored in SQLite CandidateStore.
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from sales_engine.candidates.models import (
    CandidateCompany,
    CompanyTier,
    DiscoveryObservation,
    DiscoveryRunRecord,
    DiscoveryStatus,
    MarketEvidence,
    OpportunityType,
    QualificationOutcome,
    RelationshipType,
    SourceHealthRecord,
)
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.classifier import CompanyClassifier
from sales_engine.discovery_v2.source_registry import SourceRegistry, sanitize_secret_text

logger = logging.getLogger(__name__)


_CENTRALIZED_DISCOVERY_MODES = None


def _get_centralized_discovery_modes() -> tuple[Any, ...]:
    global _CENTRALIZED_DISCOVERY_MODES
    if _CENTRALIZED_DISCOVERY_MODES is None:
        from sales_engine.discovery_v2.db_path import DiscoveryDbMode

        _CENTRALIZED_DISCOVERY_MODES = (
            DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            DiscoveryDbMode.CENTRALIZED_STRICT,
            DiscoveryDbMode.CENTRALIZED_LEGACY,
        )
    return _CENTRALIZED_DISCOVERY_MODES


def validate_discovery_store_db_path(
    raw_obj: Any,
    label: str,
    *,
    db_mode: Any,
    protected_roots: Optional[Any] = None,
) -> Path:
    """Validate an already-constructed Discovery store db_path under an explicit DiscoveryDbMode."""
    from sales_engine.db_resolver import (
        DatabaseResolutionError,
        ResolutionPolicy,
        resolve_database_path,
    )
    from sales_engine.discovery_v2.db_path import DiscoveryDbMode

    if not isinstance(raw_obj, (str, os.PathLike)):
        raise DatabaseResolutionError(
            f"{label} must expose a valid filesystem db_path under {db_mode.value}"
        )
    raw_str = os.fspath(raw_obj)
    if not isinstance(raw_str, str) or raw_str.strip().lower() == ":memory:":
        raise DatabaseResolutionError(
            f"{label} cannot use ':memory:' under {db_mode.value}"
        )

    policy_map = {
        DiscoveryDbMode.CENTRALIZED_OPERATIONAL: ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        DiscoveryDbMode.CENTRALIZED_STRICT: ResolutionPolicy.STRICT_EXPLICIT,
        DiscoveryDbMode.CENTRALIZED_LEGACY: ResolutionPolicy.LEGACY_COMPATIBLE,
    }
    policy = policy_map[db_mode]

    # Preserve cwd-relative targets opened by an already-constructed store under
    # CENTRALIZED_OPERATIONAL / CENTRALIZED_LEGACY instead of re-anchoring to repo_root.
    if db_mode is DiscoveryDbMode.CENTRALIZED_STRICT:
        resolved = resolve_database_path(
            raw_str,
            policy=ResolutionPolicy.STRICT_EXPLICIT,
            env={},
            allow_memory=False,
            protected_roots=protected_roots,
        )
        return Path(resolved)

    cwd_resolved = resolve_database_path(
        raw_str,
        policy=ResolutionPolicy.LEGACY_COMPATIBLE,
        env={},
        allow_memory=False,
        relative_to_repo_root=False,
        protected_roots=protected_roots,
    )
    resolved = resolve_database_path(
        cwd_resolved,
        policy=policy,
        env={},
        allow_memory=False,
        protected_roots=protected_roots,
    )
    return Path(resolved)


def _enforce_legacy_protected_paths(
    protected_roots: Any,
    labeled_paths: Tuple[Tuple[str, Any], ...],
) -> None:
    from sales_engine.db_resolver import enforce_protected_roots

    for label, raw_obj in labeled_paths:
        if isinstance(raw_obj, (str, os.PathLike)):
            enforce_protected_roots(raw_obj, protected_roots=protected_roots, label=label)


def validate_discovery_classifier_identity(
    classifier_obj: Any,
    *,
    expected_db_path: Path,
    db_mode: Any,
    protected_roots: Optional[Any] = None,
) -> None:
    """Ensure an explicitly provided classifier & its suppression bridge preserve centralized policy and identity."""
    from sales_engine.db_resolver import DatabaseConfigurationConflictError, DatabaseResolutionError
    from sales_engine.discovery_v2.bridges import Phase9AuthorityBridge

    if classifier_obj is None:
        raise DatabaseResolutionError(
            f"DiscoveryEngineV2 requires an active classifier under {db_mode.value}"
        )

    supp_store = getattr(classifier_obj, "suppression_store", None)
    supp_inner = getattr(supp_store, "store", None) if supp_store is not None else None

    candidate_paths: List[Tuple[str, Any]] = []
    clf_raw = getattr(classifier_obj, "db_path", None)
    if clf_raw is not None:
        candidate_paths.append(("classifier.db_path", clf_raw))
    if supp_store is not None:
        supp_raw = getattr(supp_store, "db_path", None)
        if supp_raw is not None:
            candidate_paths.append(("classifier.suppression_store.db_path", supp_raw))
        if supp_inner is not None:
            inner_raw = getattr(supp_inner, "db_path", None)
            if inner_raw is not None:
                candidate_paths.append(("classifier.suppression_store.store.db_path", inner_raw))

    if not candidate_paths or supp_store is None:
        raise DatabaseResolutionError(
            "Injected classifier does not expose an active, verifiable suppression database identity "
            f"under {db_mode.value}."
        )

    expected_norm = os.path.normcase(str(expected_db_path))
    for label, raw_val in candidate_paths:
        resolved = validate_discovery_store_db_path(
            raw_val,
            label,
            db_mode=db_mode,
            protected_roots=protected_roots,
        )
        if os.path.normcase(str(resolved)) != expected_norm:
            raise DatabaseConfigurationConflictError(
                f"Conflicting {label}={resolved} vs candidate_store={expected_db_path} under {db_mode.value}."
            )

    if not isinstance(supp_store, Phase9AuthorityBridge) or not bool(
        getattr(supp_store, "_is_centralized", False)
    ):
        raise DatabaseConfigurationConflictError(
            "Injected classifier suppression_store must use centralized Phase9AuthorityBridge "
            f"fail-closed semantics under {db_mode.value}."
        )
    bridge_mode = getattr(supp_store, "_db_mode", None)
    if bridge_mode is not None and bridge_mode is not db_mode:
        raise DatabaseConfigurationConflictError(
            f"Conflicting classifier suppression bridge db_mode={bridge_mode.value!r} "
            f"vs active {db_mode.value!r}."
        )


def validate_discovery_engine_identity(
    engine_obj: Any,
    *,
    expected_db_path: Path,
    db_mode: Any,
    expected_registry: Optional[Any] = None,
    protected_roots: Optional[Any] = None,
) -> None:
    """Ensure an injected Discovery engine's store, registry, and classifier share expected_db_path."""
    from sales_engine.db_resolver import DatabaseConfigurationConflictError

    expected_norm = os.path.normcase(str(expected_db_path))
    store_resolved = validate_discovery_store_db_path(
        getattr(getattr(engine_obj, "store", None), "db_path", None),
        "engine.store.db_path",
        db_mode=db_mode,
        protected_roots=protected_roots,
    )
    if os.path.normcase(str(store_resolved)) != expected_norm:
        raise DatabaseConfigurationConflictError(
            f"Conflicting engine.store.db_path={store_resolved} vs candidate_store={expected_db_path} under {db_mode.value}."
        )

    eng_reg = getattr(engine_obj, "registry", None)
    if eng_reg is not None:
        reg_raw = getattr(eng_reg, "db_path", None)
        if reg_raw is not None:
            reg_resolved = validate_discovery_store_db_path(
                reg_raw,
                "engine.registry.db_path",
                db_mode=db_mode,
                protected_roots=protected_roots,
            )
            if os.path.normcase(str(reg_resolved)) != expected_norm:
                raise DatabaseConfigurationConflictError(
                    f"Conflicting engine.registry.db_path={reg_resolved} vs candidate_store={expected_db_path} under {db_mode.value}."
                )
        if expected_registry is not None and eng_reg is not expected_registry:
            exp_raw = getattr(expected_registry, "db_path", None)
            if isinstance(exp_raw, (str, os.PathLike)):
                exp_reg_resolved = validate_discovery_store_db_path(
                    exp_raw,
                    "source_registry.db_path",
                    db_mode=db_mode,
                    protected_roots=protected_roots,
                )
                if os.path.normcase(str(exp_reg_resolved)) != expected_norm:
                    raise DatabaseConfigurationConflictError(
                        f"Conflicting source_registry.db_path={exp_reg_resolved} vs candidate_store={expected_db_path} under {db_mode.value}."
                    )

    validate_discovery_classifier_identity(
        getattr(engine_obj, "classifier", None),
        expected_db_path=expected_db_path,
        db_mode=db_mode,
        protected_roots=protected_roots,
    )


class DiscoveryEngineV2:
    """
    Core engine for multi-source candidate discovery.
    """

    def __init__(
        self,
        candidate_store: CandidateStore,
        classifier: Optional[CompanyClassifier] = None,
        source_registry: Optional[SourceRegistry] = None,
        *,
        db_mode: Optional[Any] = None,
        protected_roots: Optional[Any] = None,
    ):
        from sales_engine.discovery_v2.db_path import DiscoveryDbMode, resolve_discovery_db_path

        effective_mode = DiscoveryDbMode.LEGACY_P3 if db_mode is None else db_mode
        if not isinstance(effective_mode, DiscoveryDbMode):
            raise TypeError(f"db_mode must be a DiscoveryDbMode or None, not {type(db_mode).__name__}")

        self.store = candidate_store

        if effective_mode in _get_centralized_discovery_modes():
            from sales_engine.db_resolver import DatabaseConfigurationConflictError
            from sales_engine.discovery_v2.bridges import Phase9AuthorityBridge

            cand_resolved = validate_discovery_store_db_path(
                getattr(candidate_store, "db_path", None),
                "candidate_store.db_path",
                db_mode=effective_mode,
                protected_roots=protected_roots,
            )

            if source_registry is not None:
                reg_raw = getattr(source_registry, "db_path", None)
                if isinstance(reg_raw, (str, os.PathLike)):
                    reg_resolved = validate_discovery_store_db_path(
                        reg_raw,
                        "source_registry.db_path",
                        db_mode=effective_mode,
                        protected_roots=protected_roots,
                    )
                    if os.path.normcase(str(reg_resolved)) != os.path.normcase(str(cand_resolved)):
                        raise DatabaseConfigurationConflictError(
                            f"Conflicting injected source_registry db_path={reg_resolved} vs candidate_store={cand_resolved}"
                        )
                self.registry = source_registry
            else:
                self.registry = SourceRegistry(
                    db_path=str(cand_resolved),
                    db_mode=effective_mode,
                    protected_roots=protected_roots,
                )

            if classifier is not None:
                validate_discovery_classifier_identity(
                    classifier,
                    expected_db_path=cand_resolved,
                    db_mode=effective_mode,
                    protected_roots=protected_roots,
                )
                self.classifier = classifier
            else:
                authority_bridge = Phase9AuthorityBridge(
                    db_path=str(cand_resolved),
                    db_mode=effective_mode,
                    protected_roots=protected_roots,
                )
                self.classifier = CompanyClassifier(suppression_store=authority_bridge)
        else:
            if protected_roots is not None:
                supp_obj = getattr(classifier, "suppression_store", None) if classifier is not None else None
                supp_inner = getattr(supp_obj, "store", None) if supp_obj is not None else None
                _enforce_legacy_protected_paths(
                    protected_roots,
                    (
                        ("candidate_store.db_path", getattr(candidate_store, "db_path", None)),
                        ("source_registry.db_path", getattr(source_registry, "db_path", None) if source_registry is not None else None),
                        ("classifier.db_path", getattr(classifier, "db_path", None) if classifier is not None else None),
                        ("classifier.suppression_store.db_path", getattr(supp_obj, "db_path", None) if supp_obj is not None else None),
                        ("classifier.suppression_store.store.db_path", getattr(supp_inner, "db_path", None) if supp_inner is not None else None),
                    ),
                )
                if source_registry is None:
                    resolve_discovery_db_path(
                        include_candidates_env=False,
                        protected_roots=protected_roots,
                    )
            if classifier is not None:
                self.classifier = classifier
            elif protected_roots is not None or db_mode is not None:
                self.classifier = CompanyClassifier(
                    db_mode=db_mode,
                    protected_roots=protected_roots,
                )
            else:
                self.classifier = CompanyClassifier()
            self.registry = source_registry or SourceRegistry()

        self.runs: List[DiscoveryRunRecord] = []

    def discover_company(
        self,
        company_name: str,
        domain: Optional[str] = None,
        source_name: str = "manual_seed",
        discovery_mode: str = "company_first",
        raw_payload: Optional[Dict[str, Any]] = None,
        extracted_data: Optional[Dict[str, Any]] = None,
        country: Optional[str] = None,
        city: Optional[str] = None,
    ) -> Tuple[CandidateCompany, DiscoveryObservation]:
        """
        Ingest a discovered company from any source.
        Enforces canonical domain deduplication and observation recording.
        """
        raw_payload = raw_payload or {}
        extracted_data = dict(extracted_data or {})
        # Strip synthetic job fields if not genuine job-first mode
        if discovery_mode != "job_first":
            extracted_data.pop("structured_job_id", None)
            extracted_data.pop("job_id", None)

        canon_domain = self.store.canonicalize_domain(domain) if domain else None

        # Lookup or generate
        company = None
        if canon_domain:
            company = self.store.get_by_domain(canon_domain)

        company_id = company.company_id if company else self.store.generate_company_id(company_name, canon_domain, country)

        if not company:
            company = self.store.get_by_id(company_id)

        if not company:
            # Check if this company is in the Excluded Companies Registry
            is_excl = False
            excl_reason = None
            try:
                with self.store._get_connection() as conn:
                    r_has = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='excluded_companies' LIMIT 1").fetchone()
                    if r_has:
                        if canon_domain:
                            r_excl = conn.execute(
                                "SELECT exclusion_reason FROM excluded_companies WHERE canonical_domain = ? AND exclusion_status = 'ACTIVE' LIMIT 1",
                                (canon_domain,)
                            ).fetchone()
                            if r_excl:
                                is_excl = True
                                excl_reason = r_excl[0]
                        if not is_excl and company_id:
                            r_excl2 = conn.execute(
                                "SELECT exclusion_reason FROM excluded_companies WHERE candidate_id = ? AND exclusion_status = 'ACTIVE' LIMIT 1",
                                (company_id,)
                            ).fetchone()
                            if r_excl2:
                                is_excl = True
                                excl_reason = r_excl2[0]
                        if not is_excl and company_name:
                            r_excl3 = conn.execute(
                                "SELECT exclusion_reason FROM excluded_companies WHERE LOWER(company_name) = ? AND exclusion_status = 'ACTIVE' LIMIT 1",
                                (company_name.strip().lower(),)
                            ).fetchone()
                            if r_excl3:
                                is_excl = True
                                excl_reason = r_excl3[0]
            except Exception:
                pass

            init_status = DiscoveryStatus.rejected if is_excl else DiscoveryStatus.discovered
            init_outcome = QualificationOutcome.reject if is_excl else None
            init_notes = f"Auto-classified as rejected: matching active exclusion ({excl_reason})" if is_excl else None

            company = CandidateCompany(
                company_id=company_id,
                name=company_name,
                canonical_domain=canon_domain,
                country=country or extracted_data.get("country"),
                city=city or extracted_data.get("city"),
                discovery_sources=[source_name],
                status=init_status,
                qualification_outcome=init_outcome,
                manual_review_notes=init_notes,
                cold_outreach_allowed=not is_excl,
            )

        # Update metadata/aliases
        if company_name not in company.aliases:
            company.aliases.append(company_name)
        if source_name not in company.discovery_sources:
            company.discovery_sources.append(source_name)

        # Observation idempotency hash
        payload_hash = hashlib.sha256(
            f"{company_id}:{source_name}:{discovery_mode}:{sorted(extracted_data.items())}".encode("utf-8")
        ).hexdigest()[:16]
        obs_id = f"obs_{source_name}_{payload_hash}"

        obs = DiscoveryObservation(
            observation_id=obs_id,
            company_id=company.company_id,
            source_id=source_name,
            source_name=source_name,
            source_type=self.registry.get_source(source_name).type if self.registry.get_source(source_name) else "web_source",
            discovery_mode=discovery_mode,
            observed_company_name=company_name,
            observed_domain=canon_domain,
            country=country or company.country,
            city=city or company.city,
            raw_payload=raw_payload,
            extracted_data=extracted_data,
            observed_at=datetime.now(timezone.utc).isoformat(),
        )

        saved_company = self.store.upsert_company(company, observation=obs)
        return saved_company, obs

    def run_multi_source_discovery(
        self,
        sources: List[str],
        query: str,
        fetcher_funcs: Optional[Dict[str, Callable[[str], List[Dict[str, Any]]]]] = None,
        discovery_mode: str = "company_first",
    ) -> DiscoveryRunRecord:
        """
        Execute discovery across multiple registered sources with partial-failure isolation.
        Persists runs and source health metrics to SQLite CandidateStore.
        """
        # Unique timestamp + hex to avoid collision even in rapid parallel tests
        unique_suffix = f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{uuid.uuid4().hex[:6]}"
        run_id = f"run_{discovery_mode}_{unique_suffix}"
        run_rec = DiscoveryRunRecord(
            run_id=run_id,
            mode=discovery_mode,
            source_name=",".join(sources),
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        self.runs.append(run_rec)
        self.store.save_discovery_run(run_rec)

        fetcher_funcs = fetcher_funcs or {}

        for src in sources:
            cfg = self.registry.get_source(src)
            if cfg and not cfg.enabled:
                logger.info(f"Skipping disabled source: {src}")
                continue

            # Check credentials if source requires API key
            if cfg and cfg.requires_api_key:
                env_var = cfg.credential_env_var or f"{cfg.id.upper()}_API_KEY"
                import os
                if not os.environ.get(env_var):
                    err_msg = f"Source {src} requires credential '{env_var}' which is not set"
                    logger.warning(err_msg)
                    run_rec.errors.append(err_msg)
                    self.registry.record_failure(src, err_msg)
                    continue

            fetcher = fetcher_funcs.get(src)
            if not fetcher:
                # Try built-in default adapter
                if cfg:
                    from sales_engine.discovery_v2.adapters import get_default_adapter_for_source
                    fetcher = get_default_adapter_for_source(cfg)
                if not fetcher:
                    err_msg = f"Source {src} has no registered adapter"
                    logger.warning(err_msg)
                    run_rec.errors.append(err_msg)
                    self.registry.record_failure(src, err_msg)
                    continue

            try:
                raw_items = fetcher(query)
                # Enforce max_results_per_run contract
                max_results = cfg.max_results_per_run if cfg and cfg.max_results_per_run else 50
                items = raw_items[:max_results]

                for item in items:
                    c_name = item.get("company_name") or item.get("name")
                    if not c_name:
                        continue
                    c_domain = item.get("domain") or item.get("website")
                    country = item.get("country")
                    city = item.get("city")
                    raw_data = item.get("raw", {})
                    ext_data = {k: v for k, v in item.items() if k not in ("raw", "company_name", "name", "domain", "website")}
                    trust_level = item.get("trust_level", "SEARCH_RESULT")

                    # Discovery Quality Guard:
                    # In company_first mode, REJECTED_IRRELEVANT items (training, academic, pure aggregators)
                    # should not be promoted to CandidateCompany database entities.
                    if discovery_mode != "job_first" and trust_level == "REJECTED_IRRELEVANT":
                        run_rec.observations_found += 1
                        logger.info(f"Skipping promotion of irrelevant search item: {c_name} ({c_domain}) - reason: {trust_level}")
                        continue

                    # Check if candidate already exists
                    canon = self.store.canonicalize_domain(c_domain) if c_domain else None
                    existing = self.store.get_by_domain(canon) if canon else None
                    if not existing:
                        cid = self.store.generate_company_id(c_name, canon, country)
                        existing = self.store.get_by_id(cid)

                    # NO FAKE JOBS check:
                    # If this is not a job-first mode, never attach job IDs or fake jobs!
                    if discovery_mode != "job_first":
                        ext_data.pop("structured_job_id", None)
                        ext_data.pop("job_id", None)

                    comp, obs = self.discover_company(
                        company_name=c_name,
                        domain=c_domain,
                        source_name=src,
                        discovery_mode=discovery_mode,
                        raw_payload=raw_data,
                        extracted_data=ext_data,
                        country=country,
                        city=city,
                    )
                    run_rec.observations_found += 1
                    # Check whether observation was genuinely newly added
                    is_new_obs = self.store.add_observation(obs)
                    if is_new_obs:
                        run_rec.observations_created += 1

                    run_rec.candidates_discovered += 1

                    if existing:
                        run_rec.known_candidates += 1
                        run_rec.updated_candidates += 1
                        run_rec.candidates_updated += 1
                    else:
                        run_rec.new_candidates += 1

                    # Count outcome categories
                    if comp.status == DiscoveryStatus.watchlist:
                        run_rec.watchlist_candidates += 1
                    elif comp.status == DiscoveryStatus.qualified:
                        run_rec.qualified_candidates += 1
                    elif comp.status == DiscoveryStatus.rejected:
                        run_rec.rejected_candidates += 1

                self.registry.record_success(src)
            except Exception as e:
                clean_err = sanitize_secret_text(str(e))
                err_msg = f"Source {src} failed during discovery: {clean_err}"
                logger.error(err_msg)
                run_rec.errors.append(err_msg)
                self.registry.record_failure(src, clean_err)
                # Partial failure: Do NOT re-raise; allow remaining sources to proceed!

        run_rec.completed_at = datetime.now(timezone.utc).isoformat()
        if run_rec.errors and run_rec.observations_found > 0:
            run_rec.status = "partial_failure"
        elif run_rec.errors:
            run_rec.status = "failed"
        else:
            run_rec.status = "completed"

        # Persist run and source health to SQLite CandidateStore
        self.store.save_discovery_run(run_rec)
        for s_name, s_health in self.registry.health_map.items():
            self.store.save_source_health(SourceHealthRecord(
                source_name=s_health.name,
                status=s_health.status,
                success_count=s_health.success_count,
                failure_count=s_health.failure_count,
                last_success_at=s_health.last_success_at,
                last_failure_at=s_health.last_failure_at,
                last_error=s_health.last_error_message,
            ))

        return run_rec
