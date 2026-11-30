"""
tests/test_centralized_db_activation_contract.py
DB-FINAL-B1 focused contract tests for CENTRALIZED_OPERATIONAL policy,
protected-root safety boundaries, adapter parity, and legacy preservation.

Runs completely offline with synthetic directory trees only.
Never accesses operational databases, credential stores, or live providers.
"""

from __future__ import annotations

import ast
import inspect
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.db_path import BackendDbMode, resolve_backend_db_path
from sales_engine.db_resolver import (
    _DEFAULT_REPO_ROOT,
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ProtectedDatabasePathError,
    ResolutionPolicy,
    resolve_database_path,
)
from sales_engine.discovery_v2.db_path import DiscoveryDbMode, resolve_discovery_db_path


def _resolve_both_centralized(
    db_path=None,
    *,
    env=None,
    repo_root=None,
    allow_memory=None,
    protected_roots=None,
):
    backend_res = resolve_backend_db_path(
        db_path,
        mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        env=env,
        allow_memory=allow_memory,
        repo_root=repo_root,
        protected_roots=protected_roots,
    )
    discovery_res = resolve_discovery_db_path(
        db_path,
        mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        env=env,
        allow_memory=allow_memory,
        repo_root=repo_root,
        protected_roots=protected_roots,
    )
    assert backend_res == discovery_res
    return backend_res


def test_centralized_operational_explicit_absolute_and_repo_root_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adapters resolve explicit absolute and repo-root relative paths identically regardless of cwd."""
    fake_repo = tmp_path / "sales_repo"
    other_cwd = tmp_path / "unrelated_cwd"
    other_cwd.mkdir(parents=True)
    monkeypatch.chdir(other_cwd)

    explicit_abs = (tmp_path / "isolated" / "explicit.db").resolve()
    assert (
        _resolve_both_centralized(explicit_abs, env={}, repo_root=fake_repo)
        == str(explicit_abs)
    )
    assert (
        _resolve_both_centralized("data/custom_ops.db", env={}, repo_root=fake_repo)
        == str((fake_repo / "data" / "custom_ops.db").resolve())
    )
    assert (
        _resolve_both_centralized(
            env={"SALES_OUTREACH_DB": "nested/env_ops.db"},
            repo_root=fake_repo,
        )
        == str((fake_repo / "nested" / "env_ops.db").resolve())
    )


def test_centralized_operational_env_precedence_and_documented_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Consistent single env var or documented <repo_root>/data/sales_outreach.db fallback across adapters."""
    fake_repo = tmp_path / "op_repo"
    monkeypatch.chdir(tmp_path)

    p_out = (tmp_path / "env_out.db").resolve()
    p_db = (tmp_path / "env_db.db").resolve()
    p_cand = (tmp_path / "env_cand.db").resolve()

    assert (
        _resolve_both_centralized(env={"SALES_OUTREACH_DB": str(p_out)}, repo_root=fake_repo)
        == str(p_out)
    )
    assert (
        _resolve_both_centralized(env={"SALESAI_DB_PATH": str(p_db)}, repo_root=fake_repo)
        == str(p_db)
    )
    assert (
        _resolve_both_centralized(env={"SALESAI_CANDIDATES_DB": str(p_cand)}, repo_root=fake_repo)
        == str(p_cand)
    )
    assert (
        _resolve_both_centralized(env={}, repo_root=fake_repo)
        == str((fake_repo / "data" / "sales_outreach.db").resolve())
    )


def test_centralized_operational_rejects_env_and_explicit_conflicts(tmp_path: Path) -> None:
    """Conflicting env vars and explicit vs env disagreements fail closed across both adapters."""
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    db_c = tmp_path / "c.db"

    conflict_envs = [
        {"SALES_OUTREACH_DB": str(db_a), "SALESAI_DB_PATH": str(db_b)},
        {"SALESAI_DB_PATH": str(db_b), "SALESAI_CANDIDATES_DB": str(db_c)},
        {"SALES_OUTREACH_DB": str(db_a), "SALESAI_CANDIDATES_DB": str(db_c)},
    ]
    for env in conflict_envs:
        for mode_fn in (
            lambda e: resolve_backend_db_path(mode=BackendDbMode.CENTRALIZED_OPERATIONAL, env=e),
            lambda e: resolve_discovery_db_path(mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, env=e),
        ):
            with pytest.raises(DatabaseConfigurationConflictError):
                mode_fn(env)

    # Explicit path disagreeing with configured env fails closed
    for env in (
        {"SALES_OUTREACH_DB": str(db_b)},
        {"SALESAI_DB_PATH": str(db_b)},
        {"SALESAI_CANDIDATES_DB": str(db_b)},
    ):
        with pytest.raises(DatabaseConfigurationConflictError):
            resolve_backend_db_path(
                db_a,
                mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                env=env,
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            resolve_discovery_db_path(
                db_a,
                mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
                env=env,
            )


def test_centralized_operational_equivalent_normalized_and_windows_case_equivalence(
    tmp_path: Path,
) -> None:
    """Mixed slashes, '..' traversal, repo-relative equivalence, and Windows casing do not conflict."""
    fake_repo = tmp_path / "repo"
    canonical = (fake_repo / "data" / "sales_outreach.db").resolve()
    traversal = str(fake_repo / "data" / "backups" / ".." / "sales_outreach.db")
    forward_slashes = str(canonical).replace("\\", "/")
    if os.name == "nt":
        forward_slashes = forward_slashes.upper() if forward_slashes.islower() else forward_slashes.lower()

    env = {
        "SALES_OUTREACH_DB": "data/sales_outreach.db",
        "SALESAI_DB_PATH": traversal,
        "SALESAI_CANDIDATES_DB": forward_slashes,
    }
    assert (
        _resolve_both_centralized(canonical, env=env, repo_root=fake_repo)
        == str(canonical)
    )

    if os.name == "nt":
        # Case-variant env key alone works; duplicate case-variant keys fail closed
        assert (
            _resolve_both_centralized(env={"sales_outreach_db": str(canonical)}, repo_root=fake_repo)
            == str(canonical)
        )
        with pytest.raises(DatabaseConfigurationConflictError):
            resolve_backend_db_path(
                mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                env={"SALES_OUTREACH_DB": str(canonical), "sales_outreach_db": str(canonical)},
            )


def test_centralized_operational_empty_and_whitespace_handling(tmp_path: Path) -> None:
    """Empty '' env values are unset; whitespace-only env/explicit values fail without fallback."""
    fake_repo = tmp_path / "repo"
    valid = (tmp_path / "valid.db").resolve()

    # Empty string env is unset
    assert (
        _resolve_both_centralized(
            env={"SALES_OUTREACH_DB": "", "SALESAI_DB_PATH": "", "SALESAI_CANDIDATES_DB": str(valid)},
            repo_root=fake_repo,
        )
        == str(valid)
    )
    assert (
        _resolve_both_centralized(
            valid,
            env={"SALES_OUTREACH_DB": "", "SALESAI_DB_PATH": ""},
            repo_root=fake_repo,
        )
        == str(valid)
    )

    # Whitespace-only in any configured env var or explicit path fails closed (even with valid explicit/other env)
    for bad_env in (
        {"SALES_OUTREACH_DB": "   "},
        {"SALES_OUTREACH_DB": str(valid), "SALESAI_DB_PATH": "\t "},
        {"SALESAI_CANDIDATES_DB": " \n"},
    ):
        with pytest.raises(DatabaseResolutionError):
            resolve_backend_db_path(mode=BackendDbMode.CENTRALIZED_OPERATIONAL, env=bad_env, repo_root=fake_repo)
        with pytest.raises(DatabaseResolutionError):
            resolve_discovery_db_path(mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, env=bad_env, repo_root=fake_repo)
        with pytest.raises(DatabaseResolutionError):
            resolve_backend_db_path(valid, mode=BackendDbMode.CENTRALIZED_OPERATIONAL, env=bad_env, repo_root=fake_repo)

    for bad_explicit in ("", "   ", "\t"):
        with pytest.raises(DatabaseResolutionError):
            resolve_backend_db_path(bad_explicit, mode=BackendDbMode.CENTRALIZED_OPERATIONAL, repo_root=fake_repo)
        with pytest.raises(DatabaseResolutionError):
            resolve_discovery_db_path(bad_explicit, mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, repo_root=fake_repo)


def test_centralized_operational_rejects_unsafe_paths_and_default_memory(tmp_path: Path) -> None:
    """SQLite URIs, UNC, Windows device paths, ADS, NUL, drive-relative, and default :memory: fail closed."""
    unsafe_inputs = [
        "file:test.db?mode=ro",
        f"{tmp_path / 'query.db'}?cache=shared",
        r"\\server\share\sales.db",
        "//server/share/sales.db",
        r"\\.\C:\temp\sales.db",
        r"\\?\C:\temp\sales.db",
        f"{tmp_path / 'nul_byte.db'}\x00",
    ]
    if os.name == "nt":
        unsafe_inputs.extend([
            r"C:\temp\sales.db:stream",
            "C:relative_drive.db",
            r"\Sales-AI\SalesAI\data\sales_outreach.db",
            "/Sales-AI/SalesAI/data/sales_outreach.db",
            str(tmp_path / "sales_outreach.db."),
            str(tmp_path / "dir ." / "sales_outreach.db"),
            "NUL",
            "nul.db",
            str(tmp_path / "bad|name.db"),
        ])

    for bad in unsafe_inputs:
        with pytest.raises(DatabaseResolutionError):
            resolve_backend_db_path(bad, mode=BackendDbMode.CENTRALIZED_OPERATIONAL, env={})
        with pytest.raises(DatabaseResolutionError):
            resolve_discovery_db_path(bad, mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, env={})
        with pytest.raises(DatabaseResolutionError):
            resolve_backend_db_path(mode=BackendDbMode.CENTRALIZED_OPERATIONAL, env={"SALES_OUTREACH_DB": bad})
        with pytest.raises(DatabaseResolutionError):
            resolve_discovery_db_path(mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, env={"SALES_OUTREACH_DB": bad})

    # In-memory rejected by default; explicit allow_memory=True works consistently
    for mem in (":memory:", ":MEMORY:"):
        with pytest.raises(DatabaseResolutionError):
            resolve_backend_db_path(mem, mode=BackendDbMode.CENTRALIZED_OPERATIONAL, env={})
        with pytest.raises(DatabaseResolutionError):
            resolve_discovery_db_path(mem, mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, env={})
        with pytest.raises(DatabaseResolutionError):
            resolve_backend_db_path(mode=BackendDbMode.CENTRALIZED_OPERATIONAL, env={"SALES_OUTREACH_DB": mem})
        assert _resolve_both_centralized(mem, env={}, allow_memory=True) == ":memory:"
        assert _resolve_both_centralized(env={"SALES_OUTREACH_DB": mem}, allow_memory=True) == ":memory:"


def test_sibling_operational_root_backups_sidecars_and_traversal_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Synthetic sibling operational data/ root blocks direct, traversal, backup, sidecar, and fallback access."""
    fake_dev_repo = tmp_path / "Sales-AI-Dev" / "SalesAI"
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    fake_op_root = fake_op_data.parent
    monkeypatch.chdir(tmp_path)

    blocked_targets = [
        fake_op_data / "sales_outreach.db",
        fake_op_data / "sales_outreach.db-wal",
        fake_op_data / "sales_outreach.db-shm",
        fake_op_data / "sales_outreach.db-journal",
        fake_op_data / "sales_outreach.db.backup",
        fake_op_data / "sales_outreach.db.bak",
        fake_op_data / "backups" / "auto_backup.db",
        fake_op_data / "backups" / ".." / "sales_outreach.db",
        fake_dev_repo / ".." / ".." / "Sales-AI" / "SalesAI" / "data" / "sales_outreach.db",
    ]

    for target in blocked_targets:
        for mode in (BackendDbMode.CENTRALIZED_STRICT, BackendDbMode.CENTRALIZED_OPERATIONAL):
            with pytest.raises(ProtectedDatabasePathError):
                resolve_backend_db_path(
                    target,
                    mode=mode,
                    repo_root=fake_dev_repo,
                    protected_roots=[fake_op_data],
                )
        for dmode in (DiscoveryDbMode.CENTRALIZED_STRICT, DiscoveryDbMode.CENTRALIZED_OPERATIONAL):
            with pytest.raises(ProtectedDatabasePathError):
                resolve_discovery_db_path(
                    target,
                    mode=dmode,
                    repo_root=fake_dev_repo,
                    protected_roots=[fake_op_data],
                )

    # Unconfigured fallback into protected operational root is also blocked
    with pytest.raises(ProtectedDatabasePathError):
        resolve_backend_db_path(
            mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            env={},
            repo_root=fake_op_root,
            protected_roots=[fake_op_data],
        )

    # Protected file-level entry also blocks its sidecars
    specific_db = tmp_path / "protected_single" / "vault.db"
    with pytest.raises(ProtectedDatabasePathError):
        resolve_database_path(
            str(specific_db) + "-wal",
            policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[specific_db],
        )

    # STRICT_EXPLICIT mandatory protections cannot be overridden by custom protected_roots
    with pytest.raises(ProtectedDatabasePathError):
        resolve_backend_db_path(
            _DEFAULT_REPO_ROOT / "data" / "sales_outreach.db",
            mode=BackendDbMode.CENTRALIZED_STRICT,
            repo_root=fake_dev_repo,
            protected_roots=[tmp_path / "other_protected"],
        )

    # Legacy adapter modes also enforce protected_roots when explicitly supplied
    with pytest.raises(ProtectedDatabasePathError):
        resolve_backend_db_path(
            fake_op_data / "sales_outreach.db",
            mode=BackendDbMode.LEGACY_P1,
            protected_roots=[fake_op_data],
        )
    with pytest.raises(ProtectedDatabasePathError):
        resolve_discovery_db_path(
            fake_op_data / "sales_outreach.db",
            mode=DiscoveryDbMode.LEGACY_P3,
            protected_roots=[fake_op_data],
        )


def test_symlink_and_windows_junction_alias_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symlink and real Windows junction aliases targeting protected operational roots fail closed."""
    fake_dev_repo = tmp_path / "dev_repo"
    fake_op_data = tmp_path / "op_repo" / "data"
    fake_op_data.mkdir(parents=True)
    fake_dev_repo.mkdir(parents=True)

    # 1. Deterministic Path.resolve simulation for symlink/alias escape
    alias_path = tmp_path / "dev_repo" / "alias.db"
    op_resolved = (fake_op_data / "sales_outreach.db").resolve()
    orig_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if os.path.normcase(str(self)) == os.path.normcase(str(alias_path)):
            return op_resolved
        return orig_resolve(self, strict=strict)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "resolve", fake_resolve)
        with pytest.raises(ProtectedDatabasePathError):
            resolve_backend_db_path(
                alias_path,
                mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                repo_root=fake_dev_repo,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(ProtectedDatabasePathError):
            resolve_discovery_db_path(
                alias_path,
                mode=DiscoveryDbMode.CENTRALIZED_STRICT,
                repo_root=fake_dev_repo,
                protected_roots=[fake_op_data],
            )

    # 2. Real Windows directory junction test in synthetic tmp_path
    if os.name == "nt":
        junction_dir = fake_dev_repo / "data_junction"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction_dir), str(fake_op_data)],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            pytest.skip(f"Windows junction creation unavailable: {proc.stderr or proc.stdout}")
        try:
            with pytest.raises(ProtectedDatabasePathError):
                resolve_backend_db_path(
                    junction_dir / "sales_outreach.db",
                    mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                    repo_root=fake_dev_repo,
                    protected_roots=[fake_op_data],
                )
            with pytest.raises(ProtectedDatabasePathError):
                resolve_discovery_db_path(
                    junction_dir / "sales_outreach.db",
                    mode=DiscoveryDbMode.CENTRALIZED_STRICT,
                    repo_root=fake_dev_repo,
                    protected_roots=[fake_op_data],
                )
        finally:
            if junction_dir.exists():
                junction_dir.rmdir()


def test_resolution_performs_no_sqlite_or_filesystem_writes_and_preserves_legacy_defaults(
    tmp_path: Path,
) -> None:
    """Resolver creates no dirs/files/connections and no application consumer uses CENTRALIZED_OPERATIONAL yet."""
    nonexistent_dir = tmp_path / "never_created"
    target = nonexistent_dir / "test.db"
    env = {"SALES_OUTREACH_DB": str(target)}
    env_copy = dict(env)

    with patch.object(sqlite3, "connect", side_effect=AssertionError("sqlite3.connect must not be called")):
        res = _resolve_both_centralized(env=env, repo_root=tmp_path / "repo")

    assert res == str(target.resolve())
    assert not nonexistent_dir.exists()
    assert not target.exists()
    assert env == env_copy

    # Verify default modes of existing adapters and resolve_database_path remain unchanged
    assert inspect.signature(resolve_database_path).parameters["policy"].default is ResolutionPolicy.STRICT_EXPLICIT
    assert inspect.signature(resolve_backend_db_path).parameters["mode"].default is BackendDbMode.LEGACY_P1
    assert inspect.signature(resolve_discovery_db_path).parameters["mode"].default is DiscoveryDbMode.LEGACY_P3

    # Verify via AST that no migrated consumer sets CENTRALIZED_OPERATIONAL as a default parameter
    # and no unauthorized persistent activation env flag exists in production consumers.
    consumer_modules = [
        _DEFAULT_REPO_ROOT / "sales_engine" / "discovery_v2" / "source_registry.py",
        _DEFAULT_REPO_ROOT / "sales_engine" / "discovery_v2" / "bridges.py",
        _DEFAULT_REPO_ROOT / "sales_engine" / "candidates" / "backup_engine.py",
        _DEFAULT_REPO_ROOT / "sales_engine" / "candidates" / "classifier.py",
        _DEFAULT_REPO_ROOT / "scripts" / "backup_manager.py",
        _DEFAULT_REPO_ROOT / "scripts" / "run_mailbox_pilot.py",
        _DEFAULT_REPO_ROOT / "scripts" / "run_outbound_pilot.py",
        _DEFAULT_REPO_ROOT / "scripts" / "migrate_outbound_queue.py",
        _DEFAULT_REPO_ROOT / "scripts" / "setup_operators.py",
        _DEFAULT_REPO_ROOT / "backend" / "sales_ui" / "router.py",
    ]
    for path in consumer_modules:
        text = path.read_text(encoding="utf-8")
        assert "SALESAI_DB_RESOLUTION_MODE" not in text, f"Unauthorized activation flag in {path}"
        assert "CENTRALIZED_DB_ENABLED" not in text, f"Unauthorized activation flag in {path}"
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                all_defaults = list(node.args.defaults) + [
                    d for d in node.args.kw_defaults if d is not None
                ]
                for default_node in all_defaults:
                    default_src = ast.unparse(default_node)
                    assert "CENTRALIZED_OPERATIONAL" not in default_src, (
                        f"Function {node.name} in {path} defaults to CENTRALIZED_OPERATIONAL"
                    )


def test_db_final_b2a_discovery_defaults_remain_legacy_and_opt_in_only() -> None:
    """Discovery entry points preserve legacy defaults, with zero env activation flag or HTTP selector."""
    import backend.main as main_mod
    import backend.sales_ui.router as router_mod
    from sales_engine.discovery_v2 import run as run_mod, scope as scope_mod

    # 1. Existing default parameters remain legacy
    sig_main = inspect.signature(main_mod.get_discovery_services)
    assert sig_main.parameters["db_mode"].default is None
    assert sig_main.parameters["db_path"].default is None

    sig_console = inspect.signature(router_mod.get_console_services)
    assert sig_console.parameters["db_mode"].default is BackendDbMode.LEGACY_P1

    sig_cli = inspect.signature(run_mod.get_cli_services)
    assert sig_cli.parameters["db_mode"].default is DiscoveryDbMode.LEGACY_P3

    sig_runner = inspect.signature(scope_mod.DiscoveryRunner.__init__)
    assert sig_runner.parameters["db_mode"].default is None

    sig_run_disc = inspect.signature(scope_mod.run_discovery)
    assert sig_run_disc.parameters["db_mode"].default is None

    # 2. No call site in backend/ or discovery_v2/run.py activates CENTRALIZED_OPERATIONAL automatically
    for p in (
        _DEFAULT_REPO_ROOT / "backend" / "main.py",
        _DEFAULT_REPO_ROOT / "backend" / "sales_ui" / "router.py",
        _DEFAULT_REPO_ROOT / "sales_engine" / "discovery_v2" / "run.py",
    ):
        txt = p.read_text(encoding="utf-8")
        assert "get_discovery_services(db_mode=" not in txt
        assert "get_console_services(db_mode=" not in txt
        assert "get_cli_services(db_path=args.db, db_mode=" not in txt
        assert "SALESAI_ENABLE_CENTRALIZED_DB" not in txt
        assert "CENTRALIZED_DB_ACTIVE" not in txt


def test_db_final_b2a_centralized_cli_and_console_real_sqlite_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Centralized CLI and Console factories propagate one canonical SQLite DB across all Discovery stores."""
    import backend.sales_ui.router as router_mod
    from sales_engine.discovery_v2 import run as run_mod, scope as scope_mod

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = (tmp_path / "isolated_centralized.db").resolve()
    monkeypatch.setenv("SALES_OUTREACH_DB", str(target_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(target_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(target_db))

    # 1. Real SQLite propagation in get_cli_services under CENTRALIZED_OPERATIONAL
    cli_store, cli_reg, cli_clf, cli_eng, cli_bridge = run_mod.get_cli_services(
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(cli_store.db_path).resolve() == target_db
    assert Path(cli_reg.db_path).resolve() == target_db
    assert Path(cli_clf.suppression_store.db_path).resolve() == target_db
    assert cli_eng.store is cli_store
    assert cli_eng.registry is cli_reg
    assert cli_bridge.store is cli_store
    assert cli_bridge.registry is cli_reg

    # 2. Real SQLite propagation in get_console_services under CENTRALIZED_OPERATIONAL
    svcs = router_mod.get_console_services(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(svcs["cand_store"].db_path).resolve() == target_db
    assert Path(svcs["registry"].db_path).resolve() == target_db
    assert Path(svcs["classifier"].suppression_store.db_path).resolve() == target_db
    assert Path(svcs["scope_store"].db_path).resolve() == target_db
    assert Path(svcs["rev_store"].db_path).resolve() == target_db
    assert Path(svcs["inbox_store"].db_path).resolve() == target_db
    assert Path(svcs["analytics_store"].db_path).resolve() == target_db
    assert Path(svcs["exclusion_store"].db_path).resolve() == target_db
    assert svcs["discovery_runner"].registry is svcs["registry"]

    # 3. Real run_discovery under CENTRALIZED_OPERATIONAL executes against single target DB
    from sales_engine.discovery_v2.scope import DiscoveryScope

    scope_obj = DiscoveryScope(
        scope_id="scp_b2a_test",
        scope_name="B2A Test Scope",
        markets=["IT"],
        discovery_modes=["company_first"],
        source_ids=[],
        max_results=5,
        enabled=True,
    )
    svcs["scope_store"].save_scope(scope_obj)
    run_rec = scope_mod.run_discovery(
        scope_id="scp_b2a_test",
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert run_rec.status == "completed"


def test_db_final_b2a_discovery_runner_injection_and_conflict_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DiscoveryRunner preserves explicit dependencies, prevents split SourceRegistry, and rejects conflicts."""
    from unittest.mock import MagicMock
    from sales_engine.discovery_v2 import scope as scope_mod

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = (tmp_path / "runner_a.db").resolve()
    db_b = (tmp_path / "runner_b.db").resolve()

    scope_a = MagicMock()
    scope_a.db_path = str(db_a)
    cand_a = MagicMock()
    cand_a.db_path = str(db_a)
    cand_b = MagicMock()
    cand_b.db_path = str(db_b)

    # 1. When source_registry=None under CENTRALIZED_OPERATIONAL, passes cand_a.db_path to SourceRegistry
    with (
        patch.object(scope_mod, "SourceRegistry") as mock_reg_cls,
        patch.object(scope_mod, "DiscoveryEngineV2"),
    ):
        scope_mod.DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_a,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
        mock_reg_cls.assert_called_once_with(db_path=str(db_a))

    # 2. Explicit injected SourceRegistry matching db_a is preserved without instantiating a new one
    reg_a = MagicMock()
    reg_a.db_path = str(db_a)
    with (
        patch.object(scope_mod, "SourceRegistry") as mock_reg_cls,
        patch.object(scope_mod, "DiscoveryEngineV2"),
    ):
        runner = scope_mod.DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_a,
            source_registry=reg_a,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
        assert runner.registry is reg_a
        mock_reg_cls.assert_not_called()

    # 3. Conflicting injected stores or :memory: fail closed under CENTRALIZED_OPERATIONAL
    with pytest.raises(DatabaseConfigurationConflictError):
        scope_mod.DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_b,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        )
    reg_b = MagicMock()
    reg_b.db_path = str(db_b)
    with pytest.raises(DatabaseConfigurationConflictError):
        scope_mod.DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_a,
            source_registry=reg_b,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        )
    cand_mem = MagicMock()
    cand_mem.db_path = ":memory:"
    with pytest.raises(DatabaseResolutionError):
        scope_mod.DiscoveryRunner(
            scope_store=scope_a,
            candidate_store=cand_mem,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        )

    # 4. Protected root enforced on injected stores
    scope_op = MagicMock()
    scope_op.db_path = str(fake_op_data / "sales_outreach.db")
    cand_op = MagicMock()
    cand_op.db_path = str(fake_op_data / "sales_outreach.db")
    with pytest.raises(ProtectedDatabasePathError):
        scope_mod.DiscoveryRunner(
            scope_store=scope_op,
            candidate_store=cand_op,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )


def test_db_final_b2a_rejects_conflicts_and_protected_roots_before_store_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Conflicting env, explicit vs env conflict, and protected roots fail before any store constructor runs."""
    import backend.main as main_mod
    import backend.sales_ui.router as router_mod
    from sales_engine.discovery_v2 import run as run_mod, scope as scope_mod

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = str((tmp_path / "conflict_a.db").resolve())
    db_b = str((tmp_path / "conflict_b.db").resolve())

    # Reset singleton cache safely for test isolation
    saved_cache = (
        main_mod._discovery_store_inst,
        main_mod._discovery_registry_inst,
        main_mod._discovery_classifier_inst,
        main_mod._discovery_engine_inst,
        main_mod._discovery_cache_key,
    )
    main_mod._discovery_store_inst = None
    main_mod._discovery_registry_inst = None
    main_mod._discovery_classifier_inst = None
    main_mod._discovery_engine_inst = None
    main_mod._discovery_cache_key = None

    try:
        # 1. Conflicting env vars
        monkeypatch.setenv("SALES_OUTREACH_DB", db_a)
        monkeypatch.setenv("SALESAI_DB_PATH", db_b)
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_a)

        with (
            patch.object(main_mod, "_CandidateStore", side_effect=AssertionError("must not init")) as m_c,
            patch.object(main_mod, "_SourceRegistry", side_effect=AssertionError("must not init")) as m_r,
            patch.object(router_mod, "CandidateStore", side_effect=AssertionError("must not init")),
            patch.object(router_mod, "SourceRegistry", side_effect=AssertionError("must not init")),
            patch.object(run_mod, "CandidateStore", side_effect=AssertionError("must not init")),
            patch.object(run_mod, "SourceRegistry", side_effect=AssertionError("must not init")),
            patch.object(scope_mod, "DiscoveryScopeStore", side_effect=AssertionError("must not init")),
        ):
            with pytest.raises(DatabaseConfigurationConflictError):
                main_mod.get_discovery_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
            with pytest.raises(DatabaseConfigurationConflictError):
                router_mod.get_console_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
            with pytest.raises(DatabaseConfigurationConflictError):
                run_mod.get_cli_services(db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
            with pytest.raises(DatabaseConfigurationConflictError):
                scope_mod.run_discovery("scp_unused", db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
            m_c.assert_not_called()
            m_r.assert_not_called()

        # 2. Explicit path disagreeing with consistent env
        monkeypatch.setenv("SALES_OUTREACH_DB", db_a)
        monkeypatch.setenv("SALESAI_DB_PATH", db_a)
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_a)
        with (
            patch.object(main_mod, "_CandidateStore", side_effect=AssertionError("must not init")),
            patch.object(router_mod, "CandidateStore", side_effect=AssertionError("must not init")),
            patch.object(run_mod, "CandidateStore", side_effect=AssertionError("must not init")),
        ):
            with pytest.raises(DatabaseConfigurationConflictError):
                main_mod.get_discovery_services(db_path=db_b, db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
            with pytest.raises(DatabaseConfigurationConflictError):
                router_mod.get_console_services(db_path=db_b, db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
            with pytest.raises(DatabaseConfigurationConflictError):
                run_mod.get_cli_services(db_path=db_b, db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])

        # 3. Protected root rejection before store initialization
        op_db = str(fake_op_data / "sales_outreach.db")
        monkeypatch.setenv("SALES_OUTREACH_DB", op_db)
        monkeypatch.setenv("SALESAI_DB_PATH", op_db)
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", op_db)
        with (
            patch.object(main_mod, "_CandidateStore", side_effect=AssertionError("must not init")),
            patch.object(router_mod, "CandidateStore", side_effect=AssertionError("must not init")),
            patch.object(run_mod, "CandidateStore", side_effect=AssertionError("must not init")),
        ):
            with pytest.raises(ProtectedDatabasePathError):
                main_mod.get_discovery_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
            with pytest.raises(ProtectedDatabasePathError):
                router_mod.get_console_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
            with pytest.raises(ProtectedDatabasePathError):
                run_mod.get_cli_services(db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
    finally:
        (
            main_mod._discovery_store_inst,
            main_mod._discovery_registry_inst,
            main_mod._discovery_classifier_inst,
            main_mod._discovery_engine_inst,
            main_mod._discovery_cache_key,
        ) = saved_cache

def test_db_final_b2a_discovery_singleton_cache_reuse_rebind_and_failure_atomicity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery singleton cache shares one path, reuses equivalent spellings, blocks rebind, and avoids partial state."""
    from unittest.mock import MagicMock
    import backend.main as main_mod

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_one = (tmp_path / "singleton_one.db").resolve()
    db_two = (tmp_path / "singleton_two.db").resolve()

    saved_cache = (
        main_mod._discovery_store_inst,
        main_mod._discovery_registry_inst,
        main_mod._discovery_classifier_inst,
        main_mod._discovery_engine_inst,
        main_mod._discovery_cache_key,
    )
    main_mod._discovery_store_inst = None
    main_mod._discovery_registry_inst = None
    main_mod._discovery_classifier_inst = None
    main_mod._discovery_engine_inst = None
    main_mod._discovery_cache_key = None

    try:
        monkeypatch.setenv("SALES_OUTREACH_DB", str(db_one))
        monkeypatch.setenv("SALESAI_DB_PATH", str(db_one))
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_one))

        # 1. Failed mid-init leaves cache empty and allows recovery
        fake_store = MagicMock()
        fake_store.db_path = str(db_one)
        with (
            patch.object(main_mod, "_CandidateStore", return_value=fake_store),
            patch.object(main_mod, "_SourceRegistry", side_effect=RuntimeError("registry init error")),
        ):
            with pytest.raises(RuntimeError, match="registry init error"):
                main_mod.get_discovery_services(
                    db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                    protected_roots=[fake_op_data],
                )
        assert main_mod._discovery_store_inst is None
        assert main_mod._discovery_registry_inst is None
        assert main_mod._discovery_classifier_inst is None
        assert main_mod._discovery_engine_inst is None
        assert main_mod._discovery_cache_key is None

        # 2. Successful init passes same path to CandidateStore, SourceRegistry, Phase9AuthorityBridge
        with patch("sales_engine.discovery_v2.bridges.Phase9AuthorityBridge") as mock_bridge:
            bundle1 = main_mod.get_discovery_services(
                db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
            store1, reg1, clf1, eng1 = bundle1
            assert Path(store1.db_path).resolve() == db_one
            assert Path(reg1.db_path).resolve() == db_one
            mock_bridge.assert_called_once_with(
                db_path=str(db_one),
                db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
            assert eng1.store is store1
            assert eng1.registry is reg1

        # 3. Equivalent normalized path spelling reuses existing singleton bundle
        alt_one = str(db_one).replace("\\", "/")
        if os.name == "nt":
            alt_one = alt_one.lower()
        monkeypatch.setenv("SALES_OUTREACH_DB", alt_one)
        monkeypatch.setenv("SALESAI_DB_PATH", alt_one)
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", alt_one)
        bundle2 = main_mod.get_discovery_services(
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
        assert bundle2 == bundle1

        # 4. Rebind to different mode (legacy default) or different DB path fails closed
        with pytest.raises(DatabaseConfigurationConflictError):
            main_mod.get_discovery_services()

        monkeypatch.setenv("SALES_OUTREACH_DB", str(db_two))
        monkeypatch.setenv("SALESAI_DB_PATH", str(db_two))
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_two))
        with pytest.raises(DatabaseConfigurationConflictError):
            main_mod.get_discovery_services(
                db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
    finally:
        (
            main_mod._discovery_store_inst,
            main_mod._discovery_registry_inst,
            main_mod._discovery_classifier_inst,
            main_mod._discovery_engine_inst,
            main_mod._discovery_cache_key,
        ) = saved_cache


def test_db_final_b2a_relative_injected_store_and_unsupported_param_combinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relative injected paths anchor to cwd (not repo_root), and unsupported combinations fail closed."""
    from unittest.mock import MagicMock
    import backend.main as main_mod
    import backend.sales_ui.router as router_mod
    from sales_engine.discovery_v2 import run as run_mod, scope as scope_mod

    other_cwd = tmp_path / "custom_cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"

    # 1. DiscoveryRunner resolves relative injected path against cwd (matching SQLite), not repo_root
    rel_scope = MagicMock()
    rel_scope.db_path = "rel_injected.db"
    rel_cand = MagicMock()
    rel_cand.db_path = "rel_injected.db"
    expected_cwd_db = str((other_cwd / "rel_injected.db").resolve())

    with (
        patch.object(scope_mod, "SourceRegistry") as mock_reg_cls,
        patch.object(scope_mod, "DiscoveryEngineV2"),
    ):
        scope_mod.DiscoveryRunner(
            scope_store=rel_scope,
            candidate_store=rel_cand,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
        mock_reg_cls.assert_called_once_with(db_path=expected_cwd_db)

    # Under CENTRALIZED_STRICT, relative injected paths are rejected
    with pytest.raises(DatabaseResolutionError):
        scope_mod.DiscoveryRunner(
            scope_store=rel_scope,
            candidate_store=rel_cand,
            db_mode=DiscoveryDbMode.CENTRALIZED_STRICT,
        )

    # 2. Legacy get_cli_services and DiscoveryRunner still enforce protected_roots on default SourceRegistry
    op_db = str(fake_op_data / "sales_outreach.db")
    safe_db = str((tmp_path / "safe_store.db").resolve())
    monkeypatch.setenv("SALESAI_DB_PATH", op_db)
    with patch.object(run_mod, "SourceRegistry", side_effect=AssertionError("must not init")):
        with pytest.raises(ProtectedDatabasePathError):
            run_mod.get_cli_services(db_path=safe_db, protected_roots=[fake_op_data])
    safe_scope = MagicMock()
    safe_scope.db_path = safe_db
    safe_cand = MagicMock()
    safe_cand.db_path = safe_db
    with patch.object(scope_mod, "SourceRegistry", side_effect=AssertionError("must not init")):
        with pytest.raises(ProtectedDatabasePathError):
            scope_mod.DiscoveryRunner(
                scope_store=safe_scope,
                candidate_store=safe_cand,
                protected_roots=[fake_op_data],
            )

    # 3. Unsupported db_mode or explicit db_path with legacy mode fails closed
    with pytest.raises(ValueError):
        main_mod.get_discovery_services(db_mode=BackendDbMode.LEGACY_P1)
    with pytest.raises(ValueError):
        main_mod.get_discovery_services(db_path=safe_db)
    with pytest.raises(ValueError):
        router_mod.get_console_services(db_mode=BackendDbMode.LEGACY_P4)
    with pytest.raises(ValueError):
        router_mod.get_console_services(db_path=safe_db)


def test_db_final_b4a_operational_cli_defaults_remain_legacy_and_opt_in_only() -> None:
    """B4A operational CLI entry points preserve legacy defaults with zero env activation flag."""
    from scripts import (
        migrate_outbound_queue,
        run_mailbox_pilot,
        run_outbound_pilot,
        setup_operators,
    )

    assert inspect.signature(run_mailbox_pilot.MailboxPilotRunner.__init__).parameters["db_mode"].default is None
    assert inspect.signature(run_mailbox_pilot.main).parameters["db_mode"].default is None
    assert inspect.signature(run_outbound_pilot.resolve_outbound_db_path).parameters["db_mode"].default is None
    assert inspect.signature(run_outbound_pilot.main).parameters["db_mode"].default is None
    assert inspect.signature(migrate_outbound_queue.resolve_migration_db_path).parameters["db_mode"].default is None
    assert inspect.signature(migrate_outbound_queue.run_migration).parameters["db_mode"].default is None
    assert inspect.signature(migrate_outbound_queue.main).parameters["db_mode"].default is None
    assert inspect.signature(setup_operators.get_setup_auth_service).parameters["db_mode"].default is None
    assert inspect.signature(setup_operators.main).parameters["db_mode"].default is None

    for rel_path in (
        "scripts/run_mailbox_pilot.py",
        "scripts/run_outbound_pilot.py",
        "scripts/migrate_outbound_queue.py",
        "scripts/setup_operators.py",
    ):
        txt = (_DEFAULT_REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert "SALESAI_DB_RESOLUTION_MODE" not in txt
        assert "CENTRALIZED_DB_ENABLED" not in txt


def test_db_final_b4b_remaining_consumers_defaults_remain_legacy_and_no_http_exposure() -> None:
    """Backup, Classifier, and Mail-Ops retain legacy defaults and expose no HTTP DB parameters."""
    import backend.sales_ui.router as router_mod
    from sales_engine.candidates import backup_engine, classifier
    from scripts import backup_manager

    assert inspect.signature(backup_engine.resolve_configured_db_path).parameters["db_mode"].default is None
    assert inspect.signature(backup_engine.create_sqlite_online_backup).parameters["db_mode"].default is None
    assert inspect.signature(backup_manager.cmd_backup).parameters["db_mode"].default is None
    assert inspect.signature(backup_manager.main).parameters["db_mode"].default is None
    assert inspect.signature(classifier.get_default_suppression_bridge).parameters["db_mode"].default is None
    assert inspect.signature(classifier.qualify_candidate).parameters["db_mode"].default is None
    assert inspect.signature(classifier.CompanyClassifier.__init__).parameters["db_mode"].default is None
    assert (
        inspect.signature(router_mod._resolve_mail_ops_db_path).parameters["db_mode"].default
        is BackendDbMode.LEGACY_P1
    )
    assert (
        inspect.signature(router_mod._get_mail_ops_services).parameters["db_mode"].default
        is BackendDbMode.LEGACY_P1
    )

    # Confirm no HTTP route on router_mod.router exposes db_path, db_mode, or protected_roots
    forbidden_http_params = {"db_path", "db_mode", "protected_roots"}
    for route in router_mod.router.routes:
        endpoint = getattr(route, "endpoint", None)
        if endpoint is None:
            continue
        param_names = set(inspect.signature(endpoint).parameters.keys())
        exposed = param_names & forbidden_http_params
        assert not exposed, f"Route {getattr(route, 'path', endpoint)} exposes internal DB params: {exposed}"


def test_db_final_b5a_runtime_foundation_not_auto_activated_in_consumers() -> None:
    """db_runtime introduces no persistent activation flags; HTTP, CLI, and worker defaults remain legacy."""
    import backend.main as main_mod
    from sales_engine.discovery_v2 import run as discovery_run
    from sales_engine.inbox import scheduled_sync
    from sales_engine.sending import outbound_worker
    from scripts import (
        backup_manager,
        migrate_outbound_queue,
        run_mailbox_pilot,
        run_outbound_pilot,
        setup_operators,
    )

    runtime_text = (_DEFAULT_REPO_ROOT / "sales_engine" / "db_runtime.py").read_text(encoding="utf-8")
    assert "SALESAI_DB_RESOLUTION_MODE" not in runtime_text
    assert "CENTRALIZED_DB_ENABLED" not in runtime_text

    # Default module-level app and unconfigured create_app() remain legacy (no auto-activation)
    assert main_mod.app.state.db_runtime_spec is None
    assert main_mod.app.state.db_runtime_holder.active_config is None
    assert main_mod.create_app().state.db_runtime_spec is None

    # All CLI entry points and core workers default to runtime_config=None (explicit opt-in only)
    for fn in (
        discovery_run.get_cli_services,
        discovery_run.main,
        run_mailbox_pilot.resolve_mailbox_pilot_db_path,
        run_mailbox_pilot.MailboxPilotRunner.__init__,
        run_mailbox_pilot.main,
        run_outbound_pilot.resolve_outbound_db_path,
        run_outbound_pilot.get_outbound_auth_service,
        run_outbound_pilot.check_draft_eligibility,
        run_outbound_pilot.admit_draft_to_queue,
        run_outbound_pilot.get_diagnostics,
        run_outbound_pilot.execute_single_message_pilot,
        run_outbound_pilot.main,
        setup_operators.get_setup_auth_service,
        setup_operators.cmd_init_admin,
        setup_operators.cmd_create_user,
        setup_operators.cmd_list_users,
        setup_operators.cmd_deactivate_user,
        setup_operators.cmd_activate_user,
        setup_operators.main,
        migrate_outbound_queue.resolve_migration_db_path,
        migrate_outbound_queue.run_migration,
        migrate_outbound_queue.main,
        backup_manager.cmd_backup,
        backup_manager.main,
        scheduled_sync.ScheduledSyncRunner.__init__,
        outbound_worker.OutboundWorker.__init__,
    ):
        assert inspect.signature(fn).parameters["runtime_config"].default is None, (
            f"{fn.__qualname__} must default runtime_config to None"
        )

    # No persistent activation flag exists in HTTP, CLI, or worker composition modules
    for rel_path in (
        "backend/main.py",
        "backend/sales_ui/router.py",
        "backend/sales_inbox_api.py",
        "backend/sales_analytics_api.py",
        "sales_engine/discovery_v2/run.py",
        "sales_engine/inbox/scheduled_sync.py",
        "sales_engine/sending/outbound_worker.py",
        "scripts/run_mailbox_pilot.py",
        "scripts/run_outbound_pilot.py",
        "scripts/migrate_outbound_queue.py",
        "scripts/setup_operators.py",
        "scripts/backup_manager.py",
    ):
        txt = (_DEFAULT_REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert "SALESAI_DB_RESOLUTION_MODE" not in txt
        assert "CENTRALIZED_DB_ENABLED" not in txt
        assert "SALESAI_ENABLE_CENTRALIZED_DB" not in txt

    # backend/operator_auth.py remains independent of db_runtime
    auth_text = (_DEFAULT_REPO_ROOT / "backend" / "operator_auth.py").read_text(encoding="utf-8")
    assert "db_runtime" not in auth_text
