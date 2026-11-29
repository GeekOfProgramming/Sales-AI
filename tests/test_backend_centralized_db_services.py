"""
tests/test_backend_centralized_db_services.py
Focused regression tests for DB-FINAL-B2B:
Explicit centralized database resolution and singleton safety for Operator
Authentication, Sending, Inbox, and Analytics backend service factories.

Runs completely offline using synthetic temporary SQLite paths, mocked
provider/sending boundaries, and explicit protected_roots.
"""

from __future__ import annotations

import inspect
import os
from pathlib import Path
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import backend.main as main_mod
import backend.operator_auth as auth_mod
import backend.sales_analytics_api as analytics_mod
import backend.sales_inbox_api as inbox_mod
from backend.db_path import BackendDbMode
from sales_engine.db_resolver import (
    _DEFAULT_REPO_ROOT,
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ProtectedDatabasePathError,
)


@pytest.fixture
def clean_auth_singleton():
    """Isolate and restore backend.operator_auth singleton state across tests."""
    orig_svc = auth_mod._auth_service
    orig_meta = auth_mod._auth_service_cache_meta
    auth_mod._auth_service = None
    auth_mod._auth_service_cache_meta = None
    try:
        yield
    finally:
        auth_mod._auth_service = orig_svc
        auth_mod._auth_service_cache_meta = orig_meta


def test_auth_centralized_opt_in_canonical_injection_and_real_session_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_auth_singleton: None
) -> None:
    """Centralized auth resolves one canonical target, injects it, and runs real account/session flows."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = (tmp_path / "centralized_auth.db").resolve()
    monkeypatch.setenv("SALES_OUTREACH_DB", str(target_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(target_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(target_db))

    with patch("sales_engine.candidates.backup_engine.resolve_configured_db_path", side_effect=AssertionError("must not fall back")):
        svc = auth_mod.get_auth_service(
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    assert Path(svc.db_path).resolve() == target_db
    assert svc.get_user_count() == 0

    user = svc.create_user("ops_admin", "SyntheticPass2026!", role="admin", full_name="Synthetic Admin")
    assert svc.get_user_count() == 1
    assert svc.authenticate_user("ops_admin", "SyntheticPass2026!") is not None

    token = svc.create_session(user.user_id, client_ip="127.0.0.1", user_agent="pytest")
    validated = svc.validate_session(token)
    assert validated is not None
    assert validated.username == "ops_admin"
    assert svc.revoke_session(token) is True
    assert svc.validate_session(token) is None

    # Direct OperatorAuthService construction under CENTRALIZED_OPERATIONAL also works cleanly
    direct_svc = auth_mod.OperatorAuthService(
        db_path=target_db,
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(direct_svc.db_path).resolve() == target_db
    assert direct_svc.get_user_count() == 1


def test_auth_centralized_rejects_conflicts_unsafe_paths_and_protected_roots_before_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_auth_singleton: None
) -> None:
    """Conflicts, explicit-vs-env disagreements, :memory:, URIs, and protected roots fail before SQLite."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = str((tmp_path / "auth_a.db").resolve())
    db_b = str((tmp_path / "auth_b.db").resolve())

    # 1. Conflicting env targets
    monkeypatch.setenv("SALES_OUTREACH_DB", db_a)
    monkeypatch.setenv("SALESAI_DB_PATH", db_b)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_a)
    with patch.object(auth_mod, "init_auth_schema", side_effect=AssertionError("must not init schema")):
        with pytest.raises(DatabaseConfigurationConflictError):
            auth_mod.get_auth_service(
                db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            auth_mod.OperatorAuthService(
                db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )

    # 2. Explicit path vs env conflict
    monkeypatch.setenv("SALES_OUTREACH_DB", db_a)
    monkeypatch.setenv("SALESAI_DB_PATH", db_a)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_a)
    with patch.object(auth_mod, "init_auth_schema", side_effect=AssertionError("must not init schema")):
        with pytest.raises(DatabaseConfigurationConflictError):
            auth_mod.get_auth_service(
                db_path=db_b,
                db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )

    # 3. In-memory and SQLite URI rejected before init
    for bad_val in (":memory:", "file:auth.db?mode=ro", "   "):
        monkeypatch.setenv("SALES_OUTREACH_DB", bad_val)
        monkeypatch.setenv("SALESAI_DB_PATH", bad_val)
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", bad_val)
        with patch.object(auth_mod, "init_auth_schema", side_effect=AssertionError("must not init schema")):
            with pytest.raises(DatabaseResolutionError):
                auth_mod.get_auth_service(
                    db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                    protected_roots=[fake_op_data],
                )

    # 4. Protected root rejected before init
    op_db = str(fake_op_data / "sales_outreach.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", op_db)
    monkeypatch.setenv("SALESAI_DB_PATH", op_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", op_db)
    with patch.object(auth_mod, "init_auth_schema", side_effect=AssertionError("must not init schema")):
        with pytest.raises(ProtectedDatabasePathError):
            auth_mod.get_auth_service(
                db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(ProtectedDatabasePathError):
            auth_mod.OperatorAuthService(
                db_path=op_db,
                db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )


def test_auth_singleton_reuse_rebind_mode_transition_protected_check_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_auth_singleton: None
) -> None:
    """Centralized singleton reuses equivalent paths, blocks rebind/mode transitions, checks protected_roots, and resets cleanly."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_one = (tmp_path / "sub" / "auth_one.db").resolve()
    db_two = (tmp_path / "sub" / "auth_two.db").resolve()
    db_one.parent.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_one))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_one))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_one))

    svc1 = auth_mod.get_auth_service(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )

    # 1. Equivalent normalized spelling reuses exact same instance
    alt_one = str(db_one.parent / "nested" / ".." / "auth_one.db").replace("\\", "/")
    if os.name == "nt":
        alt_one = alt_one.lower()
    monkeypatch.setenv("SALES_OUTREACH_DB", alt_one)
    monkeypatch.setenv("SALESAI_DB_PATH", alt_one)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", alt_one)
    svc2 = auth_mod.get_auth_service(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert svc2 is svc1

    # 2. Protected-root check runs even when cached service already exists
    with pytest.raises(ProtectedDatabasePathError):
        auth_mod.get_auth_service(
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[db_one.parent],
        )

    # 3. Conflicting DB target rebind fails closed and preserves existing singleton
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_two))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_two))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_two))
    with pytest.raises(DatabaseConfigurationConflictError):
        auth_mod.get_auth_service(
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    assert auth_mod._auth_service is svc1

    # 4. Incompatible resolution-mode transitions fail closed
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_one))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_one))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_one))
    with pytest.raises(DatabaseConfigurationConflictError):
        auth_mod.get_auth_service(
            db_mode=BackendDbMode.CENTRALIZED_STRICT,
            protected_roots=[fake_op_data],
        )
    with pytest.raises(DatabaseConfigurationConflictError):
        auth_mod.get_auth_service()  # centralized -> legacy denied

    # 5. Resetting _auth_service = None clears stale cache metadata cleanly
    auth_mod._auth_service = None
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_two))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_two))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_two))
    svc_after_reset = auth_mod.get_auth_service(
        db_mode=BackendDbMode.CENTRALIZED_STRICT,
        protected_roots=[fake_op_data],
    )
    assert svc_after_reset is not svc1
    assert Path(svc_after_reset.db_path).resolve() == db_two

    # 6. Legacy -> centralized transition also fails closed
    auth_mod._auth_service = None
    legacy_svc = auth_mod.get_auth_service()
    assert Path(legacy_svc.db_path).resolve() == db_two
    with pytest.raises(DatabaseConfigurationConflictError):
        auth_mod.get_auth_service(
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )


def test_auth_singleton_concurrent_first_access_and_failure_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_auth_singleton: None
) -> None:
    """Concurrent first access constructs one service; constructor failure publishes no partial state and allows retry."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = str((tmp_path / "concurrent_auth.db").resolve())
    monkeypatch.setenv("SALES_OUTREACH_DB", target_db)
    monkeypatch.setenv("SALESAI_DB_PATH", target_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", target_db)

    # 1. Constructor failure leaves singleton and metadata empty, releases lock, and allows retry
    with patch.object(auth_mod, "OperatorAuthService", side_effect=RuntimeError("schema init failed")):
        with pytest.raises(RuntimeError, match="schema init failed"):
            auth_mod.get_auth_service(
                db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
    assert auth_mod._auth_service is None
    assert auth_mod._auth_service_cache_meta is None
    assert auth_mod._auth_service_lock.acquire(blocking=False)
    auth_mod._auth_service_lock.release()

    # 2. Concurrent initialization under barrier calls OperatorAuthService exactly once
    entered = threading.Event()
    proceed = threading.Event()
    count_lock = threading.Lock()
    init_calls = 0

    def slow_factory(*, db_path: str):
        nonlocal init_calls
        with count_lock:
            init_calls += 1
        entered.set()
        assert proceed.wait(timeout=5.0)
        inst = MagicMock()
        inst.db_path = db_path
        return inst

    barrier = threading.Barrier(4)
    results: list[Any] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            results.append(
                auth_mod.get_auth_service(
                    db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                    protected_roots=[fake_op_data],
                )
            )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    with patch.object(auth_mod, "OperatorAuthService", side_effect=slow_factory):
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        assert entered.wait(timeout=5.0)
        assert auth_mod._auth_service is None
        with count_lock:
            assert init_calls == 1
        proceed.set()
        for t in threads:
            t.join(timeout=5.0)
            assert not t.is_alive()

    assert not errors
    assert init_calls == 1
    assert len(results) == 4
    assert all(r is results[0] for r in results)


def test_auth_legacy_empty_candidates_and_unset_env_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_auth_singleton: None
) -> None:
    """Legacy get_auth_service handles empty env fall-through, SALESAI_CANDIDATES_DB, and unset transitions without stale state."""
    db_cand = (tmp_path / "legacy_cand.db").resolve()
    db_db = (tmp_path / "legacy_db.db").resolve()
    fake_repo_default = (tmp_path / "fake_repo_default.db").resolve()

    # Empty SALES_OUTREACH_DB falls through to SALESAI_CANDIDATES_DB under P1
    monkeypatch.setenv("SALES_OUTREACH_DB", "")
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_cand))
    svc1 = auth_mod.get_auth_service()
    assert Path(svc1.db_path).resolve() == db_cand

    # Setting SALESAI_DB_PATH switches legacy singleton cleanly
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_db))
    svc2 = auth_mod.get_auth_service()
    assert svc2 is not svc1
    assert Path(svc2.db_path).resolve() == db_db

    # Unsetting all env vars transitions cleanly to fallback instead of pinning stale svc2
    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    monkeypatch.delenv("SALESAI_CANDIDATES_DB", raising=False)
    with patch(
        "sales_engine.candidates.backup_engine.resolve_configured_db_path",
        return_value=fake_repo_default,
    ):
        svc3 = auth_mod.get_auth_service()
    assert svc3 is not svc2
    assert Path(svc3.db_path).resolve() == fake_repo_default


def test_sending_inbox_analytics_centralized_propagation_and_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_auth_singleton: None
) -> None:
    """Sending, Inbox, Analytics, and Auth resolve and propagate the exact same canonical path under CENTRALIZED_OPERATIONAL."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = (tmp_path / "unified_backend.db").resolve()
    monkeypatch.setenv("SALES_OUTREACH_DB", str(target_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(target_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(target_db))
    monkeypatch.setenv("MAILBOX_PROVIDER", "mock")

    # 1. Sending services
    with (
        patch.object(main_mod, "ReviewStore") as mock_rev,
        patch.object(main_mod, "ApprovalService"),
        patch.object(main_mod, "SuppressionStore"),
        patch.object(main_mod, "SendOrchestrator"),
        patch.object(main_mod, "AuditService"),
    ):
        main_mod.get_sending_services(
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
        mock_rev.assert_called_once_with(db_path=str(target_db))

    # 2. Inbox services
    with (
        patch.object(inbox_mod, "CandidateStore") as mock_cand,
        patch.object(inbox_mod, "InboxStore") as mock_inbox,
        patch.object(inbox_mod, "ReviewStore") as mock_rev,
        patch.object(inbox_mod, "SuppressionStore"),
        patch.object(inbox_mod, "MockMailboxProvider"),
        patch.object(inbox_mod, "ReplyClassifier"),
        patch.object(inbox_mod, "ReplySuggestionEngine"),
        patch.object(inbox_mod, "InboxSyncManager"),
        patch.object(inbox_mod, "ReplySendOrchestrator"),
    ):
        inbox_mod.get_inbox_services(
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
        mock_cand.assert_called_once_with(db_path=str(target_db))
        mock_inbox.assert_called_once_with(db_path=str(target_db))
        mock_rev.assert_called_once_with(db_path=str(target_db))

    # 3. Analytics services
    assert (
        analytics_mod.get_analytics_db_path(
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
        == str(target_db)
    )
    with (
        patch.object(analytics_mod, "AnalyticsStore") as mock_astore,
        patch.object(analytics_mod, "AnalyticsProjector") as mock_proj,
        patch.object(analytics_mod, "AnalyticsMetricsCalculator"),
        patch.object(analytics_mod, "RecommendationEngine"),
        patch.object(analytics_mod, "ModelEvaluator"),
        patch.object(analytics_mod, "AnalyticsExporter"),
    ):
        analytics_mod.get_analytics_services(
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
        mock_astore.assert_called_once_with(db_path=str(target_db))
        assert mock_proj.call_args.kwargs["db_path"] == str(target_db)

    # 4. Real synthetic SQLite check across Sending, Inbox, Analytics, and Auth
    rev_store, _, _, _, _ = main_mod.get_sending_services(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    inbox_svcs = inbox_mod.get_inbox_services(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    analytics_svcs = analytics_mod.get_analytics_services(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    auth_svc = auth_mod.get_auth_service(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(rev_store.db_path).resolve() == target_db
    assert Path(inbox_svcs["cand_store"].db_path).resolve() == target_db
    assert Path(inbox_svcs["inbox_store"].db_path).resolve() == target_db
    assert Path(inbox_svcs["rev_store"].db_path).resolve() == target_db
    assert Path(analytics_svcs["store"].db_path).resolve() == target_db
    assert Path(analytics_svcs["projector"].db_path).resolve() == target_db
    assert Path(auth_svc.db_path).resolve() == target_db


def test_sending_inbox_analytics_reject_conflicts_protected_roots_and_memory_before_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Conflicts, protected roots, :memory:, and URIs fail closed before any repository constructor executes."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = str((tmp_path / "svc_a.db").resolve())
    db_b = str((tmp_path / "svc_b.db").resolve())

    # 1. Conflicting env vars
    monkeypatch.setenv("SALES_OUTREACH_DB", db_a)
    monkeypatch.setenv("SALESAI_DB_PATH", db_b)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_a)
    with (
        patch.object(main_mod, "ReviewStore", side_effect=AssertionError("must not init")),
        patch.object(inbox_mod, "CandidateStore", side_effect=AssertionError("must not init")),
        patch.object(analytics_mod, "AnalyticsStore", side_effect=AssertionError("must not init")),
    ):
        with pytest.raises(DatabaseConfigurationConflictError):
            main_mod.get_sending_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(DatabaseConfigurationConflictError):
            inbox_mod.get_inbox_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(DatabaseConfigurationConflictError):
            analytics_mod.get_analytics_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])

    # 2. Protected roots rejected before SQLite
    op_db = str(fake_op_data / "sales_outreach.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", op_db)
    monkeypatch.setenv("SALESAI_DB_PATH", op_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", op_db)
    with (
        patch.object(main_mod, "ReviewStore", side_effect=AssertionError("must not init")),
        patch.object(inbox_mod, "CandidateStore", side_effect=AssertionError("must not init")),
        patch.object(analytics_mod, "AnalyticsStore", side_effect=AssertionError("must not init")),
    ):
        with pytest.raises(ProtectedDatabasePathError):
            main_mod.get_sending_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(ProtectedDatabasePathError):
            inbox_mod.get_inbox_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])
        with pytest.raises(ProtectedDatabasePathError):
            analytics_mod.get_analytics_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL, protected_roots=[fake_op_data])

    # 3. :memory: and SQLite URI rejected under CENTRALIZED_OPERATIONAL
    for bad in (":memory:", "file:bad.db?mode=ro"):
        monkeypatch.setenv("SALES_OUTREACH_DB", bad)
        monkeypatch.setenv("SALESAI_DB_PATH", bad)
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", bad)
        with (
            patch.object(main_mod, "ReviewStore", side_effect=AssertionError("must not init")),
            patch.object(inbox_mod, "CandidateStore", side_effect=AssertionError("must not init")),
            patch.object(analytics_mod, "AnalyticsStore", side_effect=AssertionError("must not init")),
        ):
            with pytest.raises(DatabaseResolutionError):
                main_mod.get_sending_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL)
            with pytest.raises(DatabaseResolutionError):
                inbox_mod.get_inbox_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL)
            with pytest.raises(DatabaseResolutionError):
                analytics_mod.get_analytics_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL)


def test_backend_service_legacy_defaults_and_no_premature_route_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify legacy defaults (P4/P2/P1/None), explicit rejection of unsupported combos, and zero route activation."""
    # 1. Inspect default signatures
    assert inspect.signature(auth_mod.get_auth_service).parameters["db_mode"].default is None
    assert inspect.signature(auth_mod.OperatorAuthService.__init__).parameters["db_mode"].default is None
    assert inspect.signature(main_mod.get_sending_services).parameters["db_mode"].default is None
    assert inspect.signature(inbox_mod.get_inbox_services).parameters["db_mode"].default is BackendDbMode.LEGACY_P2
    assert inspect.signature(analytics_mod.get_analytics_db_path).parameters["db_mode"].default is BackendDbMode.LEGACY_P1
    assert inspect.signature(analytics_mod.get_analytics_services).parameters["db_mode"].default is BackendDbMode.LEGACY_P1

    # 2. Verify legacy precedence defaults still hold (Sending=P4, Inbox=P2, Analytics=P1)
    p_db = str((tmp_path / "p_db.db").resolve())
    p_cand = str((tmp_path / "p_cand.db").resolve())
    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.setenv("SALESAI_DB_PATH", p_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", p_cand)
    monkeypatch.setenv("MAILBOX_PROVIDER", "mock")

    with (
        patch.object(main_mod, "ReviewStore") as mock_send_rev,
        patch.object(main_mod, "ApprovalService"),
        patch.object(main_mod, "SuppressionStore"),
        patch.object(main_mod, "SendOrchestrator"),
        patch.object(main_mod, "AuditService"),
    ):
        main_mod.get_sending_services()
        # LEGACY_P4 ignores SALESAI_DB_PATH/SALESAI_CANDIDATES_DB -> "data/sales_outreach.db"
        mock_send_rev.assert_called_once_with(db_path="data/sales_outreach.db")

    with (
        patch.object(inbox_mod, "CandidateStore") as mock_inbox_cand,
        patch.object(inbox_mod, "InboxStore"),
        patch.object(inbox_mod, "ReviewStore"),
        patch.object(inbox_mod, "SuppressionStore"),
        patch.object(inbox_mod, "MockMailboxProvider"),
        patch.object(inbox_mod, "ReplyClassifier"),
        patch.object(inbox_mod, "ReplySuggestionEngine"),
        patch.object(inbox_mod, "InboxSyncManager"),
        patch.object(inbox_mod, "ReplySendOrchestrator"),
    ):
        inbox_mod.get_inbox_services()
        # LEGACY_P2 honors SALESAI_DB_PATH
        mock_inbox_cand.assert_called_once_with(db_path=p_db)

    monkeypatch.delenv("SALESAI_DB_PATH", raising=False)
    # LEGACY_P1 honors SALESAI_CANDIDATES_DB
    assert analytics_mod.get_analytics_db_path() == p_cand

    # 3. Unsupported parameter combinations fail closed
    with pytest.raises(ValueError):
        main_mod.get_sending_services(db_mode=BackendDbMode.LEGACY_P1)
    with pytest.raises(ValueError):
        main_mod.get_sending_services(db_path=p_db)
    with pytest.raises(ValueError):
        inbox_mod.get_inbox_services(db_mode=BackendDbMode.LEGACY_P4)
    with pytest.raises(ValueError):
        inbox_mod.get_inbox_services(db_path=p_db)
    with pytest.raises(ValueError):
        analytics_mod.get_analytics_services(db_mode=BackendDbMode.LEGACY_P2)
    with pytest.raises(ValueError):
        analytics_mod.get_analytics_services(db_path=p_db)
    with pytest.raises(ValueError):
        auth_mod.get_auth_service(db_mode=BackendDbMode.LEGACY_P4)

    # 4. No route handler automatically activates CENTRALIZED_OPERATIONAL or env activation flags
    for path in (
        _DEFAULT_REPO_ROOT / "backend" / "main.py",
        _DEFAULT_REPO_ROOT / "backend" / "operator_auth.py",
        _DEFAULT_REPO_ROOT / "backend" / "sales_inbox_api.py",
        _DEFAULT_REPO_ROOT / "backend" / "sales_analytics_api.py",
    ):
        text = path.read_text(encoding="utf-8")
        assert "get_sending_services(db_mode=" not in text
        assert "get_inbox_services(db_mode=" not in text
        assert "get_analytics_services(db_mode=" not in text
        assert "get_auth_service(db_mode=" not in text
        assert "SALESAI_ENABLE_CENTRALIZED_DB" not in text
