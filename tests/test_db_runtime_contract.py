"""
tests/test_db_runtime_contract.py
DB-FINAL-B5A focused contract tests for the shared immutable database runtime
configuration foundation:
- sales_engine/db_runtime.py
- backend/db_path.py runtime interoperability
- sales_engine/discovery_v2/db_path.py runtime interoperability

Verifies immutability, canonical path identity, conflict/drift/protected-root/
junction/memory/unsafe-path rejection, thread-safe holder lifecycle, zero side
effects, dependency direction (Sales Engine never imports Backend), and
preservation of legacy inactive defaults.

Runs completely offline with disposable synthetic directory trees only.
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
import os
from pathlib import Path
import sqlite3
import subprocess
from unittest.mock import patch

import pytest

from backend.db_path import (
    BackendDbMode,
    backend_db_mode_for_policy,
    resolve_backend_db_path_for_runtime,
)
from sales_engine.db_resolver import (
    _DEFAULT_REPO_ROOT,
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ProtectedDatabasePathError,
    ResolutionPolicy,
)
from sales_engine.db_runtime import (
    DatabaseConfigurationDriftError,
    DatabaseRuntimeConfig,
    DatabaseRuntimeConfigHolder,
    resolve_database_runtime_config,
)
from sales_engine.discovery_v2.db_path import (
    DiscoveryDbMode,
    discovery_db_mode_for_policy,
    resolve_discovery_db_path_for_runtime,
)


def test_runtime_config_creation_immutability_and_canonical_identity(tmp_path: Path) -> None:
    """Explicit CENTRALIZED_OPERATIONAL creation produces an immutable config with canonical paths."""
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    repo_root = (tmp_path / "dev_repo").resolve()
    target_db = (tmp_path / "synth_data" / "primary.db").resolve()

    alt_slashes = str(target_db).replace("\\", "/")
    alt_traversal = str(tmp_path / "synth_data" / "nested" / ".." / "primary.db")
    if os.name == "nt":
        alt_slashes = alt_slashes.lower()

    env = {
        "SALES_OUTREACH_DB": str(target_db),
        "SALESAI_DB_PATH": alt_slashes,
        "SALESAI_CANDIDATES_DB": alt_traversal,
    }
    env_before = dict(env)

    with (
        patch("pathlib.Path.mkdir", side_effect=AssertionError("mkdir must not run")),
        patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run")),
    ):
        cfg = resolve_database_runtime_config(
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            env=env,
            repo_root=repo_root,
            protected_roots=[fake_op_data, fake_op_data],  # deduplicated
        )

    assert env == env_before  # zero env mutation
    assert not target_db.parent.exists()  # zero filesystem writes
    assert cfg.policy is ResolutionPolicy.CENTRALIZED_OPERATIONAL
    assert cfg.is_centralized_operational is True
    assert cfg.canonical_db_path == target_db
    assert cfg.db_path_str == str(target_db)
    assert cfg.protected_roots == (fake_op_data,)
    assert cfg.repo_root == repo_root

    # Frozen dataclass immutability & immutable tuple for protected_roots
    with pytest.raises(FrozenInstanceError):
        cfg.canonical_db_path = tmp_path / "other.db"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        cfg.policy = ResolutionPolicy.LEGACY_COMPATIBLE  # type: ignore[misc]
    assert isinstance(cfg.protected_roots, tuple)

    # No credentials, secrets, or raw environment snapshots stored on config
    field_names = set(DatabaseRuntimeConfig.__dataclass_fields__.keys())
    assert field_names == {"policy", "canonical_db_path", "protected_roots", "repo_root"}


def test_runtime_config_distinct_policy_semantics_and_direct_invariants(tmp_path: Path) -> None:
    """STRICT_EXPLICIT and LEGACY_COMPATIBLE are distinct from CENTRALIZED_OPERATIONAL; direct invalid construction fails."""
    repo_root = (tmp_path / "repo").resolve()
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    db_a = (tmp_path / "a.db").resolve()
    db_b = (tmp_path / "b.db").resolve()

    cfg_op = resolve_database_runtime_config(
        db_path=db_a,
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        env={},
        repo_root=repo_root,
        protected_roots=[fake_op_data],
    )
    cfg_strict = resolve_database_runtime_config(
        db_path=db_a,
        policy=ResolutionPolicy.STRICT_EXPLICIT,
        env={},
        repo_root=repo_root,
        protected_roots=[fake_op_data],
    )
    cfg_legacy = resolve_database_runtime_config(
        db_path=db_a,
        policy=ResolutionPolicy.LEGACY_COMPATIBLE,
        env={"SALES_OUTREACH_DB": str(db_b)},  # LEGACY_COMPATIBLE lets explicit win over env
        repo_root=repo_root,
        protected_roots=[fake_op_data],
    )

    assert cfg_op.is_centralized_operational is True
    assert cfg_strict.is_centralized_operational is False
    assert cfg_legacy.is_centralized_operational is False
    assert not cfg_op.is_equivalent_to(cfg_strict)
    assert not cfg_op.is_equivalent_to(cfg_legacy)
    assert not cfg_strict.is_equivalent_to(cfg_legacy)

    # Direct construction cannot bypass protected roots, relative paths, or invalid types
    with pytest.raises(ProtectedDatabasePathError):
        DatabaseRuntimeConfig(
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            canonical_db_path=fake_op_data / "sales_outreach.db",
            protected_roots=(fake_op_data,),
            repo_root=repo_root,
        )
    with pytest.raises(DatabaseResolutionError):
        DatabaseRuntimeConfig(
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            canonical_db_path=Path("relative/db.db"),
            protected_roots=(),
            repo_root=repo_root,
        )
    with pytest.raises(TypeError):
        DatabaseRuntimeConfig(
            policy="centralized_operational",  # type: ignore[arg-type]
            canonical_db_path=db_a,
            protected_roots=(),
            repo_root=repo_root,
        )


def test_runtime_config_conflicts_invalid_paths_memory_protected_roots_and_junctions(
    tmp_path: Path,
) -> None:
    """Conflicts, explicit-vs-env mismatches, invalid paths, :memory:, protected roots, and junctions fail closed."""
    repo_root = (tmp_path / "repo").resolve()
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    fake_op_data.mkdir(parents=True, exist_ok=True)
    db_a = (tmp_path / "db_a.db").resolve()
    db_b = (tmp_path / "db_b.db").resolve()

    # 1. Conflicting env vars
    with pytest.raises(DatabaseConfigurationConflictError):
        resolve_database_runtime_config(
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            env={"SALES_OUTREACH_DB": str(db_a), "SALESAI_DB_PATH": str(db_b)},
            repo_root=repo_root,
            protected_roots=[fake_op_data],
        )

    # 2. Explicit vs env conflict
    with pytest.raises(DatabaseConfigurationConflictError):
        resolve_database_runtime_config(
            db_path=db_a,
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            env={"SALESAI_CANDIDATES_DB": str(db_b)},
            repo_root=repo_root,
            protected_roots=[fake_op_data],
        )

    # 3. Invalid paths and :memory:
    for bad in (":memory:", "   ", "", "file:bad.db?mode=ro", r"\\server\share\bad.db", "NUL"):
        with pytest.raises(DatabaseResolutionError):
            resolve_database_runtime_config(
                db_path=bad,
                policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                env={},
                repo_root=repo_root,
                protected_roots=[fake_op_data],
            )

    # 4. Protected-root rejection (direct and via synthetic Windows junction alias)
    with pytest.raises(ProtectedDatabasePathError):
        resolve_database_runtime_config(
            db_path=fake_op_data / "sales_outreach.db",
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            env={},
            repo_root=repo_root,
            protected_roots=[fake_op_data],
        )

    if os.name == "nt":
        junction_dir = tmp_path / "junction_alias_to_op"
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction_dir), str(fake_op_data)],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0 and junction_dir.exists():
            try:
                with pytest.raises(ProtectedDatabasePathError):
                    resolve_database_runtime_config(
                        db_path=junction_dir / "sales_outreach.db",
                        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                        env={},
                        repo_root=repo_root,
                        protected_roots=[fake_op_data],
                    )
            finally:
                if junction_dir.exists():
                    junction_dir.rmdir()


def test_runtime_config_drift_detection_and_equivalent_spelling_acceptance(tmp_path: Path) -> None:
    """validate_consistency accepts equivalent normalized spellings and fails closed on physical/policy drift."""
    repo_root = (tmp_path / "repo").resolve()
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    db_a = (tmp_path / "dir_a" / "shared.db").resolve()
    db_b = (tmp_path / "dir_b" / "other.db").resolve()

    cfg = resolve_database_runtime_config(
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        env={"SALES_OUTREACH_DB": str(db_a)},
        repo_root=repo_root,
        protected_roots=[fake_op_data],
    )

    # Equivalent spelling moved to a different primary env var with slashes / traversal / case -> accepted
    alt_path = str(tmp_path / "dir_a" / "sub" / ".." / "shared.db").replace("\\", "/")
    if os.name == "nt":
        alt_path = alt_path.lower()
    assert cfg.validate_consistency(env={"SALESAI_CANDIDATES_DB": alt_path}) == db_a
    assert cfg.validate_consistency(env={}) == db_a
    assert cfg.validate_consistency(db_path=alt_path, env={"SALESAI_DB_PATH": str(db_a)}) == db_a

    # Physical target drift in env -> fails closed
    with pytest.raises(DatabaseConfigurationDriftError):
        cfg.validate_consistency(env={"SALES_OUTREACH_DB": str(db_b)})

    # Simultaneous explicit + env drift to another DB -> fails closed
    with pytest.raises(DatabaseConfigurationDriftError):
        cfg.validate_consistency(db_path=db_b, env={"SALES_OUTREACH_DB": str(db_b)})

    # Newly conflicting env vars -> fails closed
    with pytest.raises(DatabaseConfigurationDriftError):
        cfg.validate_consistency(env={"SALES_OUTREACH_DB": str(db_a), "SALESAI_DB_PATH": str(db_b)})

    # Invalid / memory env drift -> fails closed
    with pytest.raises(DatabaseResolutionError):
        cfg.validate_consistency(env={"SALES_OUTREACH_DB": ":memory:"})
    with pytest.raises(DatabaseResolutionError):
        cfg.validate_consistency(env={"SALES_OUTREACH_DB": "   "})

    # Policy drift -> fails closed
    with pytest.raises(DatabaseConfigurationDriftError):
        cfg.validate_consistency(policy=ResolutionPolicy.STRICT_EXPLICIT, env={})

    # Tightening protected_roots onto active DB -> fails closed
    with pytest.raises(ProtectedDatabasePathError):
        cfg.validate_consistency(env={}, protected_roots=[db_a.parent])

    # Unset ({}) and empty ("") env transitions across all three origins (explicit, env, fallback)
    # preserve the pinned canonical target and NEVER silently rebind to another DB or fallback.
    cfg_explicit = resolve_database_runtime_config(
        db_path=db_a,
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        env={},
        repo_root=repo_root,
        protected_roots=[fake_op_data],
    )
    cfg_from_env = resolve_database_runtime_config(
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        env={"SALES_OUTREACH_DB": str(db_a)},
        repo_root=repo_root,
        protected_roots=[fake_op_data],
    )
    cfg_fallback = resolve_database_runtime_config(
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        env={},
        repo_root=repo_root,
        protected_roots=[fake_op_data],
    )
    expected_fallback = (repo_root / "data" / "sales_outreach.db").resolve()
    assert cfg_fallback.canonical_db_path == expected_fallback

    for pinned_cfg, expected_target in (
        (cfg_explicit, db_a),
        (cfg_from_env, db_a),
        (cfg_fallback, expected_fallback),
    ):
        assert pinned_cfg.validate_consistency(env={}) == expected_target
        assert pinned_cfg.validate_consistency(env={"SALES_OUTREACH_DB": ""}) == expected_target
        assert pinned_cfg.validate_consistency(env={"SALESAI_DB_PATH": ""}) == expected_target
        # Rebinding to a different target still fails closed
        with pytest.raises(DatabaseConfigurationDriftError):
            pinned_cfg.validate_consistency(env={"SALES_OUTREACH_DB": str(db_b)})


def test_holder_lifecycle_concurrency_idempotent_reuse_and_no_partial_state(tmp_path: Path) -> None:
    """Holder supports thread-safe publication, equivalent reuse, incompatible rejection, and no reset bypass."""
    repo_root = (tmp_path / "repo").resolve()
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    db_a = (tmp_path / "holder_a.db").resolve()
    db_b = (tmp_path / "holder_b.db").resolve()

    holder = DatabaseRuntimeConfigHolder()
    assert holder.active_config is None
    assert holder.is_active is False
    assert holder.validate_active(env={}) is None
    # No public reset method allowing silent rebinding in production
    assert not hasattr(holder, "reset")
    assert not hasattr(holder, "clear")

    # Failed initialization leaves zero partial state
    with pytest.raises(DatabaseConfigurationConflictError):
        holder.initialize_from_resolution(
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            env={"SALES_OUTREACH_DB": str(db_a), "SALESAI_DB_PATH": str(db_b)},
            repo_root=repo_root,
            protected_roots=[fake_op_data],
        )
    assert holder.active_config is None
    assert holder.is_active is False

    # Concurrent equivalent initialization succeeds safely and publishes one shared config
    def _init_worker(idx: int) -> DatabaseRuntimeConfig:
        env_key = ("SALES_OUTREACH_DB", "SALESAI_DB_PATH", "SALESAI_CANDIDATES_DB")[idx % 3]
        return holder.initialize_from_resolution(
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            env={env_key: str(db_a)},
            repo_root=repo_root,
            protected_roots=[fake_op_data],
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_init_worker, range(12)))

    first = results[0]
    assert all(r is first for r in results)
    assert holder.active_config is first
    assert holder.validate_active(env={"SALES_OUTREACH_DB": str(db_a)}) == db_a

    # Incompatible reinitialization (different DB or different policy or different protected roots) fails closed
    with pytest.raises(DatabaseConfigurationConflictError):
        holder.initialize_from_resolution(
            db_path=db_b,
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            env={},
            repo_root=repo_root,
            protected_roots=[fake_op_data],
        )
    with pytest.raises(DatabaseConfigurationConflictError):
        holder.initialize_from_resolution(
            db_path=db_a,
            policy=ResolutionPolicy.STRICT_EXPLICIT,
            env={},
            repo_root=repo_root,
            protected_roots=[fake_op_data],
        )
    # Active config remains intact after rejected reinitialization
    assert holder.active_config is first


def test_adapter_interoperability_legacy_preservation_and_dependency_direction(tmp_path: Path) -> None:
    """Backend & Discovery adapters interoperate cleanly with DatabaseRuntimeConfig while keeping dependency direction."""
    repo_root = (tmp_path / "repo").resolve()
    fake_op_data = (tmp_path / "Sales-AI" / "SalesAI" / "data").resolve()
    db_a = (tmp_path / "interop_a.db").resolve()
    db_b = (tmp_path / "interop_b.db").resolve()

    # Policy conversion lives in respective adapters
    assert backend_db_mode_for_policy(ResolutionPolicy.CENTRALIZED_OPERATIONAL) is BackendDbMode.CENTRALIZED_OPERATIONAL
    assert backend_db_mode_for_policy(ResolutionPolicy.STRICT_EXPLICIT) is BackendDbMode.CENTRALIZED_STRICT
    assert backend_db_mode_for_policy(ResolutionPolicy.LEGACY_COMPATIBLE) is BackendDbMode.CENTRALIZED_LEGACY
    assert discovery_db_mode_for_policy(ResolutionPolicy.CENTRALIZED_OPERATIONAL) is DiscoveryDbMode.CENTRALIZED_OPERATIONAL
    assert discovery_db_mode_for_policy(ResolutionPolicy.STRICT_EXPLICIT) is DiscoveryDbMode.CENTRALIZED_STRICT
    assert discovery_db_mode_for_policy(ResolutionPolicy.LEGACY_COMPATIBLE) is DiscoveryDbMode.CENTRALIZED_LEGACY

    # Inactive (None) preserves distinct legacy P1/P4/P3 behavior without collapsing
    legacy_env = {"SALES_OUTREACH_DB": str(db_a), "SALESAI_DB_PATH": str(db_b)}
    assert resolve_backend_db_path_for_runtime(None, env=legacy_env, fallback_mode=BackendDbMode.LEGACY_P1) == str(db_a)
    assert resolve_discovery_db_path_for_runtime(None, env=legacy_env, fallback_mode=DiscoveryDbMode.LEGACY_P3) == str(db_b)

    # Active runtime config aligns Backend and Discovery onto one canonical DB and catches drift
    cfg = resolve_database_runtime_config(
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        env={"SALES_OUTREACH_DB": str(db_a)},
        repo_root=repo_root,
        protected_roots=[fake_op_data],
    )
    assert resolve_backend_db_path_for_runtime(cfg, env={"SALESAI_DB_PATH": str(db_a)}) == str(db_a)
    assert resolve_discovery_db_path_for_runtime(cfg, env={"SALESAI_CANDIDATES_DB": str(db_a)}) == str(db_a)

    with pytest.raises(DatabaseConfigurationDriftError):
        resolve_backend_db_path_for_runtime(cfg, env={"SALES_OUTREACH_DB": str(db_b)})
    with pytest.raises(DatabaseConfigurationDriftError):
        resolve_discovery_db_path_for_runtime(cfg, env={"SALESAI_DB_PATH": str(db_b)})

    # Dependency direction: sales_engine/db_runtime.py must NEVER import backend or fastapi
    runtime_src = (_DEFAULT_REPO_ROOT / "sales_engine" / "db_runtime.py").read_text(encoding="utf-8")
    tree = ast.parse(runtime_src, filename="sales_engine/db_runtime.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(("backend", "fastapi")), f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith(("backend", "fastapi")), f"Forbidden import from: {mod}"
