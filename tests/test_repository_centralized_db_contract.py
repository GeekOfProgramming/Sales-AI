"""
tests/test_repository_centralized_db_contract.py
DB-FINAL-B3 focused contract tests for standalone Sales repositories:
- InboxStore
- MailboxRepository
- ReviewStore
- SourceRegistry
- Phase9AuthorityBridge

Verifies centralized opt-in, canonical path parity, explicit injection boundaries,
fail-closed validation before mkdir/SQLite, and legacy default preservation.
"""

from __future__ import annotations

import inspect
import os
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sales_engine.db_resolver import (
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ProtectedDatabasePathError,
    ResolutionPolicy,
)
from sales_engine.discovery_v2.bridges import Phase9AuthorityBridge, SuppressionLookupError
from sales_engine.discovery_v2.db_path import DiscoveryDbMode
from sales_engine.discovery_v2.source_registry import SourceRegistry
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.store import InboxStore, get_default_inbox_db_path
from sales_engine.sending.review_store import ReviewStore, get_default_db_path
from sales_engine.sending.suppression_store import SuppressionStore


def _clear_db_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("SALES_OUTREACH_DB", "SALESAI_DB_PATH", "SALESAI_CANDIDATES_DB"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize(
    "env_key",
    ["SALES_OUTREACH_DB", "SALESAI_DB_PATH", "SALESAI_CANDIDATES_DB"],
)
def test_centralized_opt_in_single_env_and_parity_across_all_five_repositories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_key: str
) -> None:
    """All five repositories resolve the exact same canonical path under centralized opt-in."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = (tmp_path / f"repo_shared_{env_key.lower()}.db").resolve()
    monkeypatch.setenv(env_key, str(target_db))

    inbox = InboxStore(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    mailbox = MailboxRepository(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    review = ReviewStore(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    registry = SourceRegistry(
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    bridge = Phase9AuthorityBridge(
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )

    resolved_targets = {
        Path(inbox.db_path).resolve(),
        Path(mailbox.db_path).resolve(),
        Path(review.db_path).resolve(),
        Path(registry.db_path).resolve(),
        Path(bridge.db_path).resolve(),
    }
    assert resolved_targets == {target_db}


def test_equivalent_normalized_env_paths_succeed_across_all_five_repositories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Equivalent normalized paths (mixed slashes, '..', case) do not conflict under centralized opt-in."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    canonical = (tmp_path / "sub" / "shared.db").resolve()
    alt_traversal = str(tmp_path / "sub" / "nested" / ".." / "shared.db")
    alt_slashes = str(canonical).replace("\\", "/")
    if os.name == "nt":
        alt_slashes = alt_slashes.lower()

    monkeypatch.setenv("SALES_OUTREACH_DB", str(canonical))
    monkeypatch.setenv("SALESAI_DB_PATH", alt_traversal)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", alt_slashes)

    inbox = InboxStore(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
    mailbox = MailboxRepository(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
    review = ReviewStore(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
    registry = SourceRegistry(db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
    bridge = Phase9AuthorityBridge(db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])

    assert Path(inbox.db_path) == canonical
    assert Path(mailbox.db_path) == canonical
    assert Path(review.db_path) == canonical
    assert Path(registry.db_path) == canonical
    assert Path(bridge.db_path) == canonical


def test_injected_paths_never_reread_env_and_auto_migrate_false_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicitly injected paths ignore ambient conflicting env and MailboxRepository preserves auto_migrate=False."""
    injected = str((tmp_path / "injected_only.db").resolve())
    other = str((tmp_path / "other_ambient.db").resolve())

    # Conflicting ambient env must not affect legacy injected paths
    monkeypatch.setenv("SALES_OUTREACH_DB", other)
    monkeypatch.setenv("SALESAI_DB_PATH", "   ")
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", other)

    inbox = InboxStore(db_path=injected)
    mailbox = MailboxRepository(db_path=injected)
    review = ReviewStore(db_path=injected)
    registry = SourceRegistry(db_path=injected)
    bridge = Phase9AuthorityBridge(db_path=injected)

    assert Path(inbox.db_path) == Path(injected)
    assert Path(mailbox.db_path) == Path(injected)
    assert Path(review.db_path) == Path(injected)
    assert Path(registry.db_path) == Path(injected)
    assert Path(bridge.db_path) == Path(injected)

    # Verify MailboxRepository auto_migrate=False creates no mailbox_* tables on init
    assert inspect.signature(MailboxRepository.__init__).parameters["auto_migrate"].default is False
    fresh_mailbox_db = tmp_path / "no_auto_migrate.db"
    mb = MailboxRepository(db_path=fresh_mailbox_db)
    assert mb.db_path == fresh_mailbox_db
    assert not fresh_mailbox_db.exists()


def test_centralized_failure_ordering_before_mkdir_or_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Conflicts, explicit-vs-env mismatch, protected roots, URIs, and :memory: fail BEFORE mkdir/SQLite."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = str((tmp_path / "a.db").resolve())
    db_b = str((tmp_path / "b.db").resolve())
    op_db = str(fake_op_data / "sales_outreach.db")

    def _assert_no_side_effects():
        return (
            patch("pathlib.Path.mkdir", side_effect=AssertionError("mkdir must not run")),
            patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run")),
        )

    # 1. Conflicting env vars
    monkeypatch.setenv("SALES_OUTREACH_DB", db_a)
    monkeypatch.setenv("SALESAI_DB_PATH", db_b)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_a)
    p_mkdir, p_sql = _assert_no_side_effects()
    with p_mkdir, p_sql:
        with pytest.raises(DatabaseConfigurationConflictError):
            InboxStore(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(DatabaseConfigurationConflictError):
            MailboxRepository(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(DatabaseConfigurationConflictError):
            ReviewStore(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(DatabaseConfigurationConflictError):
            SourceRegistry(db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(DatabaseConfigurationConflictError):
            Phase9AuthorityBridge(db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])

    # 2. Explicit path vs env conflict
    monkeypatch.setenv("SALES_OUTREACH_DB", db_a)
    monkeypatch.setenv("SALESAI_DB_PATH", db_a)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_a)
    p_mkdir, p_sql = _assert_no_side_effects()
    with p_mkdir, p_sql:
        with pytest.raises(DatabaseConfigurationConflictError):
            InboxStore(db_path=db_b, db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(DatabaseConfigurationConflictError):
            MailboxRepository(db_path=db_b, db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(DatabaseConfigurationConflictError):
            ReviewStore(db_path=db_b, db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(DatabaseConfigurationConflictError):
            SourceRegistry(db_path=db_b, db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(DatabaseConfigurationConflictError):
            Phase9AuthorityBridge(db_path=db_b, db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])

    # 3. Protected-root rejection
    monkeypatch.setenv("SALES_OUTREACH_DB", op_db)
    monkeypatch.setenv("SALESAI_DB_PATH", op_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", op_db)
    p_mkdir, p_sql = _assert_no_side_effects()
    with p_mkdir, p_sql:
        with pytest.raises(ProtectedDatabasePathError):
            InboxStore(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(ProtectedDatabasePathError):
            MailboxRepository(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(ProtectedDatabasePathError):
            ReviewStore(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(ProtectedDatabasePathError):
            SourceRegistry(db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(ProtectedDatabasePathError):
            Phase9AuthorityBridge(db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])

    # 4. Unsafe URI and default :memory: rejection
    for bad in (":memory:", "file:bad.db?mode=ro", r"\\server\share\bad.db", "   "):
        monkeypatch.setenv("SALES_OUTREACH_DB", bad)
        monkeypatch.setenv("SALESAI_DB_PATH", bad)
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", bad)
        p_mkdir, p_sql = _assert_no_side_effects()
        with p_mkdir, p_sql:
            with pytest.raises(DatabaseResolutionError):
                InboxStore(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL)
            with pytest.raises(DatabaseResolutionError):
                MailboxRepository(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL)
            with pytest.raises(DatabaseResolutionError):
                ReviewStore(db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL)
            with pytest.raises(DatabaseResolutionError):
                SourceRegistry(db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL)
            with pytest.raises(DatabaseResolutionError):
                Phase9AuthorityBridge(db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL)


def test_phase9_authority_bridge_dependency_injection_and_conflict_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase9AuthorityBridge validates injected suppression_store identity, blocks conflicts, and creates no DB."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = (tmp_path / "bridge_a.db").resolve()
    db_b = (tmp_path / "bridge_b.db").resolve()

    rev_a = ReviewStore(db_path=db_a)
    supp_a = SuppressionStore(rev_a)
    supp_a.add_suppression(email="blocked@example.com", reason="opt_out", company_domain="blocked-domain.it")

    # 1. Valid injected SuppressionStore works cleanly under CENTRALIZED_OPERATIONAL
    bridge = Phase9AuthorityBridge(
        suppression_store=supp_a,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(bridge.db_path) == db_a
    assert bridge.is_domain_suppressed("blocked-domain.it") is True

    # 2. Unverifiable injected dependency without db_path fails closed
    opaque_store = MagicMock(spec=[])
    with pytest.raises(DatabaseResolutionError):
        Phase9AuthorityBridge(
            suppression_store=opaque_store,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        )

    # 3. Conflicting injected store vs explicit db_path or ambient env fails closed
    with pytest.raises(DatabaseConfigurationConflictError):
        Phase9AuthorityBridge(
            suppression_store=supp_a,
            db_path=db_b,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_b))
    with pytest.raises(DatabaseConfigurationConflictError):
        Phase9AuthorityBridge(
            suppression_store=supp_a,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    # 4. Conflicting dual attributes (suppression_store.db_path vs suppression_store.store.db_path) fail closed
    _clear_db_env(monkeypatch)
    dual_conflict = MagicMock()
    dual_conflict.db_path = db_a
    dual_conflict.store = MagicMock()
    dual_conflict.store.db_path = db_b
    with pytest.raises(DatabaseConfigurationConflictError):
        Phase9AuthorityBridge(
            suppression_store=dual_conflict,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    # 5. Dual-attribute protected_roots bypass and opaque store protected_roots bypass in legacy mode both fail closed
    dual_protected = MagicMock()
    dual_protected.db_path = db_a
    dual_protected.store = MagicMock()
    dual_protected.store.db_path = fake_op_data / "sales_outreach.db"
    with pytest.raises(ProtectedDatabasePathError):
        Phase9AuthorityBridge(
            suppression_store=dual_protected,
            db_path=db_a,
            protected_roots=[fake_op_data],
        )
    with pytest.raises(DatabaseResolutionError):
        Phase9AuthorityBridge(
            suppression_store=opaque_store,
            db_path=db_a,
            protected_roots=[fake_op_data],
        )

    # 6. Relative injected store path resolves against CWD under CENTRALIZED_OPERATIONAL, rejected under STRICT
    rel_dir = tmp_path / "rel_cwd"
    rel_dir.mkdir()
    monkeypatch.chdir(rel_dir)
    rel_store = MagicMock()
    rel_store.db_path = Path("sub/rel_supp.db")
    rel_store.store = None
    bridge_rel = Phase9AuthorityBridge(
        suppression_store=rel_store,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(bridge_rel.db_path) == (rel_dir / "sub" / "rel_supp.db").resolve()
    with pytest.raises(DatabaseResolutionError):
        Phase9AuthorityBridge(
            suppression_store=rel_store,
            db_mode=DiscoveryDbMode.CENTRALIZED_STRICT,
            protected_roots=[fake_op_data],
        )

    # 7. CENTRALIZED_LEGACY preserves explicit-store-wins-over-ambient-env semantics (distinct from OPERATIONAL)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_b))
    bridge_legacy = Phase9AuthorityBridge(
        suppression_store=supp_a,
        db_mode=DiscoveryDbMode.CENTRALIZED_LEGACY,
        protected_roots=[fake_op_data],
    )
    assert Path(bridge_legacy.db_path) == db_a

    # 8. Centralized bridge targeting a nonexistent DB does NOT create the DB file and fails closed on lookup;
    #    legacy bridge preserves historical missing-database False return without creating the DB file.
    _clear_db_env(monkeypatch)
    nonexistent_db = tmp_path / "never_created_dir" / "bridge_only.db"
    with patch("sqlite3.connect", side_effect=AssertionError("must not connect on init")):
        bridge_ro = Phase9AuthorityBridge(
            db_path=nonexistent_db,
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    assert Path(bridge_ro.db_path) == nonexistent_db.resolve()
    assert not nonexistent_db.parent.exists()
    with pytest.raises(SuppressionLookupError, match="does not exist"):
        bridge_ro.is_domain_suppressed("example.com")
    with pytest.raises(SuppressionLookupError, match="does not exist"):
        bridge_ro.is_email_suppressed("user@example.com")
    assert not nonexistent_db.exists()
    assert not nonexistent_db.parent.exists()

    bridge_legacy_missing = Phase9AuthorityBridge(db_path=nonexistent_db)
    assert bridge_legacy_missing.is_domain_suppressed("example.com") is False
    assert not nonexistent_db.exists()


def test_legacy_repository_defaults_and_protected_roots_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normal legacy defaults (P2/P2/P4/narrow P3) and constructors remain unchanged."""
    p_out = str((tmp_path / "leg_out.db").resolve())
    p_db = str((tmp_path / "leg_db.db").resolve())
    p_cand = str((tmp_path / "leg_cand.db").resolve())

    # 1. Default signatures remain legacy (db_mode=None)
    assert inspect.signature(InboxStore.__init__).parameters["db_mode"].default is None
    assert inspect.signature(MailboxRepository.__init__).parameters["db_mode"].default is None
    assert inspect.signature(ReviewStore.__init__).parameters["db_mode"].default is None
    assert inspect.signature(SourceRegistry.__init__).parameters["db_mode"].default is None
    assert inspect.signature(Phase9AuthorityBridge.__init__).parameters["db_mode"].default is None

    # 2. Legacy precedence contracts intact
    assert get_default_inbox_db_path(env={}) == Path("data/sales_outreach.db")
    assert get_default_inbox_db_path(env={"SALES_OUTREACH_DB": "", "SALESAI_DB_PATH": p_db}) == Path(p_db)
    assert get_default_inbox_db_path(env={"SALESAI_CANDIDATES_DB": p_cand}) == Path("data/sales_outreach.db")
    assert get_default_inbox_db_path(env={"SALESAI_DB_PATH": p_db}) == Path(p_db)
    assert get_default_inbox_db_path(env={"SALES_OUTREACH_DB": p_out, "SALESAI_DB_PATH": p_db}) == Path(p_out)

    # Intentional InboxStore validation change: whitespace-only explicit or env paths fail closed
    with pytest.raises(DatabaseResolutionError):
        get_default_inbox_db_path(env={"SALES_OUTREACH_DB": "   "})
    with pytest.raises(DatabaseResolutionError):
        get_default_inbox_db_path(env={"SALESAI_DB_PATH": "   "})
    with patch("sqlite3.connect", side_effect=AssertionError("must not connect")):
        with pytest.raises(DatabaseResolutionError):
            InboxStore(db_path="   ")
    monkeypatch.setenv("SALES_OUTREACH_DB", p_out)
    empty_fallback = InboxStore(db_path="")
    assert empty_fallback.db_path == Path(p_out)

    assert get_default_db_path(env={}) == Path("data/sales_outreach.db")
    assert get_default_db_path(env={"SALESAI_DB_PATH": p_db, "SALESAI_CANDIDATES_DB": p_cand}) == Path("data/sales_outreach.db")
    assert get_default_db_path(env={"SALES_OUTREACH_DB": p_out}) == Path(p_out)

    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", p_cand)
    with (
        patch.object(SourceRegistry, "_load_configs"),
        patch.object(SourceRegistry, "_init_health_db"),
    ):
        assert SourceRegistry().db_path == "data/sales_outreach.db"
    assert Phase9AuthorityBridge().db_path == "data/sales_outreach.db"

    # 3. protected_roots is enforced even in legacy mode when explicitly supplied
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    with patch("sqlite3.connect", side_effect=AssertionError("must not connect")):
        with pytest.raises(ProtectedDatabasePathError):
            InboxStore(db_path=fake_op_data / "sales_outreach.db", protected_roots=[fake_op_data])
        with pytest.raises(ProtectedDatabasePathError):
            MailboxRepository(db_path=fake_op_data / "sales_outreach.db", protected_roots=[fake_op_data])
        with pytest.raises(ProtectedDatabasePathError):
            ReviewStore(db_path=fake_op_data / "sales_outreach.db", protected_roots=[fake_op_data])
        with pytest.raises(ProtectedDatabasePathError):
            SourceRegistry(db_path=fake_op_data / "sales_outreach.db", protected_roots=[fake_op_data])
        with pytest.raises(ProtectedDatabasePathError):
            Phase9AuthorityBridge(db_path=fake_op_data / "sales_outreach.db", protected_roots=[fake_op_data])


def test_existing_centralized_backend_and_discovery_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Existing centralized Backend and Discovery factories integrate cleanly with the five repositories."""
    import backend.main as main_mod
    import backend.sales_inbox_api as inbox_mod
    import backend.sales_ui.router as router_mod
    from backend.db_path import BackendDbMode
    from sales_engine.discovery_v2 import run as run_mod

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = (tmp_path / "integrated_ops.db").resolve()
    monkeypatch.setenv("SALES_OUTREACH_DB", str(target_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(target_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(target_db))
    monkeypatch.setenv("MAILBOX_PROVIDER", "mock")

    rev_store, _, _, _, _ = main_mod.get_sending_services(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    inbox_svcs = inbox_mod.get_inbox_services(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    console_svcs = router_mod.get_console_services(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    cli_store, cli_reg, cli_clf, _, _ = run_mod.get_cli_services(
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )

    assert Path(rev_store.db_path).resolve() == target_db
    assert Path(inbox_svcs["inbox_store"].db_path).resolve() == target_db
    assert Path(inbox_svcs["rev_store"].db_path).resolve() == target_db
    assert Path(console_svcs["registry"].db_path).resolve() == target_db
    assert Path(console_svcs["classifier"].suppression_store.db_path).resolve() == target_db
    assert Path(cli_store.db_path).resolve() == target_db
    assert Path(cli_reg.db_path).resolve() == target_db
    assert Path(cli_clf.suppression_store.db_path).resolve() == target_db
