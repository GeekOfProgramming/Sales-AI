"""
tests/test_cli_centralized_db_contract.py
DB-FINAL-B4A focused contract tests for operational CLI entry points:
- scripts/run_mailbox_pilot.py
- scripts/run_outbound_pilot.py
- scripts/migrate_outbound_queue.py
- scripts/setup_operators.py

Verifies explicit centralized opt-in, canonical path propagation across all
downstream stores and authentication services, conflict/protected-root/unsafe-path
rejection before side effects, call-time migration resolution and dry-run contracts,
and preservation of normal legacy defaults.

Zero operational database access, zero external IMAP/SMTP/provider calls,
zero DPAPI access, and synthetic operator accounts only.
"""

from __future__ import annotations

import inspect
import os
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import backend.operator_auth as auth_mod
from backend.db_path import BackendDbMode
from sales_engine.db_resolver import (
    _DEFAULT_REPO_ROOT,
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ProtectedDatabasePathError,
    ResolutionPolicy,
)
from scripts import (
    migrate_outbound_queue,
    run_mailbox_pilot,
    run_outbound_pilot,
    setup_operators,
)


def _clear_db_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("SALES_OUTREACH_DB", "SALESAI_DB_PATH", "SALESAI_CANDIDATES_DB"):
        monkeypatch.delenv(key, raising=False)


def _reset_auth_singleton() -> None:
    auth_mod._auth_service = None
    auth_mod._auth_service_cache_meta = None


@pytest.fixture(autouse=True)
def _clean_auth_singleton():
    _reset_auth_singleton()
    yield
    _reset_auth_singleton()


# =============================================================================
# 1. Common CLI Entry-Point Centralized Resolution Contracts
# =============================================================================


@pytest.mark.parametrize(
    "env_key",
    ["SALES_OUTREACH_DB", "SALESAI_DB_PATH", "SALESAI_CANDIDATES_DB"],
)
def test_common_centralized_opt_in_canonical_parity_across_all_four_clis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_key: str
) -> None:
    """All four operational CLIs resolve the exact same canonical path under CENTRALIZED_OPERATIONAL."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = (tmp_path / f"cli_shared_{env_key.lower()}.db").resolve()
    monkeypatch.setenv(env_key, str(target_db))

    with patch.object(run_mailbox_pilot, "MailboxCredentialStore", return_value=MagicMock()):
        mb_runner = run_mailbox_pilot.MailboxPilotRunner(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    out_db = run_outbound_pilot.resolve_outbound_db_path(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    mig_db = migrate_outbound_queue.resolve_migration_db_path(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    auth_svc = setup_operators.get_setup_auth_service(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )

    resolved_targets = {
        Path(mb_runner.db_path).resolve(),
        Path(mb_runner.repo.db_path).resolve(),
        Path(out_db).resolve(),
        Path(mig_db).resolve(),
        Path(auth_svc.db_path).resolve(),
    }
    assert resolved_targets == {target_db}


def test_common_equivalent_normalized_env_targets_and_repo_root_anchoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Equivalent normalized env targets succeed; relative paths anchor to REPO_ROOT even outside repo cwd."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    (tmp_path / "sub").mkdir(parents=True, exist_ok=True)
    canonical = (tmp_path / "sub" / "shared_cli.db").resolve()
    alt_traversal = str(tmp_path / "sub" / "nested" / ".." / "shared_cli.db")
    alt_slashes = str(canonical).replace("\\", "/")
    if os.name == "nt":
        alt_slashes = alt_slashes.lower()

    monkeypatch.setenv("SALES_OUTREACH_DB", str(canonical))
    monkeypatch.setenv("SALESAI_DB_PATH", alt_traversal)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", alt_slashes)

    assert Path(
        run_mailbox_pilot.resolve_mailbox_pilot_db_path(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    ) == canonical
    assert Path(
        run_outbound_pilot.resolve_outbound_db_path(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    ) == canonical
    assert Path(
        migrate_outbound_queue.resolve_migration_db_path(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    ) == canonical
    auth_svc = setup_operators.get_setup_auth_service(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(auth_svc.db_path).resolve() == canonical

    # Repository-root anchoring for relative env target even when cwd is outside repo
    outside_cwd = tmp_path / "external_cwd"
    outside_cwd.mkdir()
    monkeypatch.chdir(outside_cwd)
    rel_target = "data/synthetic_rel_cli_anchor.db"
    expected_anchored = (_DEFAULT_REPO_ROOT / rel_target).resolve()
    monkeypatch.setenv("SALES_OUTREACH_DB", rel_target)
    monkeypatch.setenv("SALESAI_DB_PATH", rel_target)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", rel_target)

    assert Path(
        run_mailbox_pilot.resolve_mailbox_pilot_db_path(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    ) == expected_anchored
    assert Path(
        run_outbound_pilot.resolve_outbound_db_path(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    ) == expected_anchored
    assert Path(
        migrate_outbound_queue.resolve_migration_db_path(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    ) == expected_anchored


def test_common_conflicts_protected_roots_unsafe_paths_fail_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Conflicts, explicit-vs-env mismatch, protected roots, unsafe paths, and :memory: fail BEFORE SQLite/mkdir."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = str((tmp_path / "cli_a.db").resolve())
    db_b = str((tmp_path / "cli_b.db").resolve())
    op_db = str(fake_op_data / "sales_outreach.db")

    def _no_side_effects():
        return (
            patch("pathlib.Path.mkdir", side_effect=AssertionError("mkdir must not run")),
            patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run")),
            patch.object(
                run_mailbox_pilot,
                "MailboxCredentialStore",
                side_effect=AssertionError("MailboxCredentialStore must not run"),
            ),
        )

    # 1. Conflicting environment targets
    monkeypatch.setenv("SALES_OUTREACH_DB", db_a)
    monkeypatch.setenv("SALESAI_DB_PATH", db_b)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_a)
    p1, p2, p3 = _no_side_effects()
    with p1, p2, p3:
        with pytest.raises(DatabaseConfigurationConflictError):
            run_mailbox_pilot.MailboxPilotRunner(
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            run_outbound_pilot.check_draft_eligibility(
                None,
                "drf_1",
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            migrate_outbound_queue.run_migration(
                dry_run=True,
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            setup_operators.cmd_list_users(
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )

    # 2. Explicit path vs environment conflict
    monkeypatch.setenv("SALES_OUTREACH_DB", db_a)
    monkeypatch.setenv("SALESAI_DB_PATH", db_a)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_a)
    p1, p2, p3 = _no_side_effects()
    with p1, p2, p3:
        with pytest.raises(DatabaseConfigurationConflictError):
            run_mailbox_pilot.MailboxPilotRunner(
                db_path=db_b,
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            run_outbound_pilot.get_diagnostics(
                db_path=db_b,
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            migrate_outbound_queue.run_migration(
                db_path=db_b,
                dry_run=True,
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            setup_operators.cmd_init_admin(
                db_path=db_b,
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )

    # 3. Protected-root rejection (both centralized and explicit legacy protected_roots)
    monkeypatch.setenv("SALES_OUTREACH_DB", op_db)
    monkeypatch.setenv("SALESAI_DB_PATH", op_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", op_db)
    p1, p2, p3 = _no_side_effects()
    with p1, p2, p3:
        for mode in (ResolutionPolicy.CENTRALIZED_OPERATIONAL, None):
            with pytest.raises(ProtectedDatabasePathError):
                run_mailbox_pilot.MailboxPilotRunner(db_mode=mode, protected_roots=[fake_op_data])
            with pytest.raises(ProtectedDatabasePathError):
                run_outbound_pilot.get_diagnostics(db_mode=mode, protected_roots=[fake_op_data])
            with pytest.raises(ProtectedDatabasePathError):
                migrate_outbound_queue.run_migration(dry_run=True, db_mode=mode, protected_roots=[fake_op_data])
            with pytest.raises(ProtectedDatabasePathError):
                setup_operators.cmd_list_users(db_mode=mode, protected_roots=[fake_op_data])

    # 4. Unsafe paths & :memory: rejection
    for bad in (":memory:", "file:bad.db?mode=ro", r"\\server\share\bad.db", "   ", ""):
        monkeypatch.setenv("SALES_OUTREACH_DB", bad)
        monkeypatch.setenv("SALESAI_DB_PATH", bad)
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", bad)
        p1, p2, p3 = _no_side_effects()
        with p1, p2, p3:
            with pytest.raises(DatabaseResolutionError):
                run_mailbox_pilot.MailboxPilotRunner(
                    db_path=bad,
                    db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                )
            with pytest.raises(DatabaseResolutionError):
                run_outbound_pilot.check_draft_eligibility(
                    bad,
                    "drf_1",
                    db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                )
            with pytest.raises(DatabaseResolutionError):
                migrate_outbound_queue.run_migration(
                    bad,
                    dry_run=True,
                    db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                )
            with pytest.raises(DatabaseResolutionError):
                setup_operators.get_setup_auth_service(
                    db_path=bad,
                    db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                )


def test_common_distinct_policy_semantics_strict_vs_legacy_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """STRICT_EXPLICIT and LEGACY_COMPATIBLE keep their distinct non-identical semantics."""
    db_a = str((tmp_path / "pol_a.db").resolve())
    db_b = str((tmp_path / "pol_b.db").resolve())
    monkeypatch.setenv("SALES_OUTREACH_DB", db_a)
    monkeypatch.setenv("SALESAI_DB_PATH", db_b)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_a)

    # LEGACY_COMPATIBLE uses P-1 first-match without conflict error
    assert Path(
        run_mailbox_pilot.resolve_mailbox_pilot_db_path(db_mode=ResolutionPolicy.LEGACY_COMPATIBLE)
    ) == Path(db_a)
    assert Path(
        run_outbound_pilot.resolve_outbound_db_path(db_mode=ResolutionPolicy.LEGACY_COMPATIBLE)
    ) == Path(db_a)
    assert Path(
        migrate_outbound_queue.resolve_migration_db_path(db_mode=ResolutionPolicy.LEGACY_COMPATIBLE)
    ) == Path(db_a)

    # STRICT_EXPLICIT rejects conflicts and rejects relative paths
    with pytest.raises(DatabaseConfigurationConflictError):
        run_outbound_pilot.resolve_outbound_db_path(db_mode=ResolutionPolicy.STRICT_EXPLICIT)

    _clear_db_env(monkeypatch)
    with pytest.raises(DatabaseResolutionError):
        run_mailbox_pilot.resolve_mailbox_pilot_db_path(
            db_path="data/rel_strict.db",
            db_mode=ResolutionPolicy.STRICT_EXPLICIT,
        )


# =============================================================================
# 2. Mailbox Pilot CLI Contracts
# =============================================================================


def test_mailbox_pilot_canonical_propagation_invalid_explicit_paths_and_no_imap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MailboxPilotRunner propagates one canonical path to all stores, rejects ''/'   '/:memory:, and uses no IMAP."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = (tmp_path / "mailbox_canon.db").resolve()
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(target_db))

    mock_cred = MagicMock()
    mock_cred.list_configured_refs.return_value = []
    mock_provider = MagicMock()
    mock_provider.connect.side_effect = AssertionError("IMAP connect must not be called")

    runner = run_mailbox_pilot.MailboxPilotRunner(
        db_path=None,
        cred_store=mock_cred,
        provider_factory=lambda acc: mock_provider,
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(runner.db_path) == target_db
    assert Path(runner.repo.db_path) == target_db
    # auto_migrate=False preserved: DB file not created merely by runner init
    assert not target_db.exists()

    # ScheduledSyncRunner inherits runner.repo with the exact same canonical path
    sched = run_mailbox_pilot.ScheduledSyncRunner(
        mailbox_repo=runner.repo,
        credential_store=mock_cred,
    )
    assert Path(sched.repo.db_path) == target_db

    # Verify CandidateStore & ReviewStore receive exact same runner.db_path in staging path (no live IMAP)
    fake_client = MagicMock()
    fake_provider = MagicMock()
    fake_provider.connect.return_value = fake_client
    fake_provider.list_folders.return_value = []
    runner.provider_factory = lambda acc: fake_provider
    with (
        patch.object(runner, "validate_preflight", return_value={"safety_passed": True, "errors": []}),
        patch.object(runner.repo, "apply_migrations"),
        patch.object(runner.repo, "save_account"),
        patch.object(run_mailbox_pilot, "CandidateStore") as mock_cand,
        patch.object(run_mailbox_pilot, "ReviewStore") as mock_rev,
        patch.object(run_mailbox_pilot, "MailboxReconciliationService"),
        patch.object(run_mailbox_pilot, "MailboxSyncOrchestrator"),
    ):
        runner.execute_pilot_sample_staging(dry_run=True)
        mock_cand.assert_called_once_with(db_path=str(target_db))
        mock_rev.assert_called_once_with(db_path=str(target_db))

    # Distinguish None vs "" vs "   " vs ":memory:" (even in legacy mode, "" never falls back!)
    for bad_explicit in ("", "   ", ":memory:"):
        with (
            patch.object(run_mailbox_pilot, "MailboxRepository", side_effect=AssertionError("must not init repo")),
            patch.object(run_mailbox_pilot, "MailboxCredentialStore", side_effect=AssertionError("must not init creds")),
        ):
            with pytest.raises(DatabaseResolutionError):
                run_mailbox_pilot.MailboxPilotRunner(db_path=bad_explicit)
            with pytest.raises(DatabaseResolutionError):
                run_mailbox_pilot.MailboxPilotRunner(
                    db_path=bad_explicit,
                    db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                )


# =============================================================================
# 3. Outbound Pilot CLI Contracts (Auth Alignment & Safeguards)
# =============================================================================


def test_outbound_pilot_auth_consistency_singleton_guard_and_safeguards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outbound pilot aligns OperatorAuthService with the exact centralized DB and preserves safeguards."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = (tmp_path / "outbound_a.db").resolve()
    db_b = (tmp_path / "outbound_b.db").resolve()
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_a))

    # 1. Centralized auth service aligns with the exact resolved outbound DB
    auth_svc = run_outbound_pilot.get_outbound_auth_service(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(auth_svc.db_path).resolve() == db_a
    # Provision synthetic operator in db_a
    auth_svc.create_user("synthetic_op", "StrongPass!234", role="operator", full_name="Synthetic Op")

    # 2. Singleton guard preserved: cannot silently rebind auth to db_b or fall back to legacy mode
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_b))
    with pytest.raises(DatabaseConfigurationConflictError):
        run_outbound_pilot.get_outbound_auth_service(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    with pytest.raises(DatabaseConfigurationConflictError):
        run_outbound_pilot.get_outbound_auth_service(db_path=db_a, db_mode=None)

    # Restore env to db_a
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_a))

    # 3. Configuration conflict in execute_single_message_pilot fails closed BEFORE queue/SMTP
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_b))
    with (
        patch.object(run_outbound_pilot, "OutboundQueueStore", side_effect=AssertionError("must not open queue")),
        patch.object(run_outbound_pilot, "RegisterItSMTPAdapter", side_effect=AssertionError("must not send")),
    ):
        with pytest.raises(DatabaseConfigurationConflictError):
            run_outbound_pilot.execute_single_message_pilot(
                db_path=None,
                job_id="job_missing",
                allowed_recipient="rcpt@example.com",
                dry_run=True,
                operator_username="synthetic_op",
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)

    # 4. check_draft_eligibility propagates canonical path to all stores consistently
    fake_repo = MagicMock()
    fake_repo.get_draft.return_value = None
    with (
        patch.object(run_outbound_pilot, "MailboxRepository", return_value=fake_repo) as mock_repo,
        patch.object(run_outbound_pilot, "OutboundSafeguardService") as mock_safe,
        patch.object(run_outbound_pilot, "OutboundQueueStore") as mock_qstore,
    ):
        elig = run_outbound_pilot.check_draft_eligibility(
            db_path=None,
            draft_id="drf_check",
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
        assert elig["eligible"] is False
        mock_repo.assert_called_once_with(db_path=str(db_a), auto_migrate=False)
        mock_safe.assert_called_once_with(db_path=str(db_a))
        mock_qstore.assert_called_once_with(db_path=str(db_a), auto_apply_schema=False)

    # 5. admit_draft_to_queue preserves eligibility rejection and existing parameter contract (no verify_operator)
    assert "verify_operator" not in inspect.signature(run_outbound_pilot.admit_draft_to_queue).parameters
    assert "verify_operator" not in inspect.signature(run_outbound_pilot.execute_single_message_pilot).parameters
    with patch.object(
        run_outbound_pilot,
        "check_draft_eligibility",
        return_value={"eligible": False, "reasons": ["Draft not found"], "is_expired": False},
    ):
        with pytest.raises(ValueError, match="not eligible for queue admission"):
            run_outbound_pilot.admit_draft_to_queue(
                db_path=None,
                draft_id="drf_unapproved",
                allowed_recipient="rcpt@example.com",
                operator_username="synthetic_op",
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )


# =============================================================================
# 4. Migration Entry-Point Contracts
# =============================================================================


def test_migration_call_time_resolution_import_time_change_and_dry_run_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Migration resolves at call time (no stale import-time env), validates before SQLite, and preserves dry-run."""
    # Static DEFAULT_DB_PATH eliminates stale import-time env capture
    assert migrate_outbound_queue.DEFAULT_DB_PATH == "data/sales_outreach.db"

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_1 = (tmp_path / "mig_1.db").resolve()
    db_2 = (tmp_path / "mig_2.db").resolve()

    # Changing SALES_OUTREACH_DB after import takes effect immediately at call time
    _clear_db_env(monkeypatch)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_1))
    assert migrate_outbound_queue.resolve_migration_db_path() == str(db_1)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_2))
    assert migrate_outbound_queue.resolve_migration_db_path() == str(db_2)

    # Centralized mode resolves via any of the 3 env vars at call time
    _clear_db_env(monkeypatch)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_1))
    assert Path(
        migrate_outbound_queue.resolve_migration_db_path(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    ) == db_1

    # Missing target DB raises FileNotFoundError BEFORE sqlite3.connect (even in dry_run)
    with patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run for missing DB")):
        with pytest.raises(FileNotFoundError):
            migrate_outbound_queue.run_migration(
                dry_run=True,
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )

    # Create a real synthetic SQLite DB with minimal table and verify --dry-run does NOT alter schema
    con = sqlite3.connect(str(db_1))
    con.execute("CREATE TABLE synthetic_existing (id INTEGER PRIMARY KEY);")
    con.commit()
    con.close()

    res_dry = migrate_outbound_queue.run_migration(
        dry_run=True,
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert res_dry["status"] == "success"
    assert res_dry["dry_run"] is True
    assert Path(res_dry["db_path"]) == db_1
    assert any("Would create table outbound_jobs" in c for c in res_dry["changes_applied"])

    # Confirm dry-run applied ZERO DDL mutations to the synthetic DB
    con_check = sqlite3.connect(str(db_1))
    tables_after_dry = {
        r[0] for r in con_check.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
    }
    con_check.close()
    assert tables_after_dry == {"synthetic_existing"}

    # Verify live migration on the synthetic temp DB creates outbound_jobs & outbound_attempts cleanly
    res_live = migrate_outbound_queue.run_migration(
        dry_run=False,
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert res_live["status"] == "success"
    assert res_live["dry_run"] is False
    assert res_live["integrity"] == "ok"
    assert res_live["foreign_key_violations"] == 0

    con_check2 = sqlite3.connect(str(db_1))
    tables_after_live = {
        r[0] for r in con_check2.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
    }
    con_check2.close()
    assert {"synthetic_existing", "outbound_jobs", "outbound_attempts"}.issubset(tables_after_live)


# =============================================================================
# 5. Operator Setup CLI Contracts
# =============================================================================


def test_setup_operators_centralized_synthetic_provisioning_and_conflict_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """setup_operators aligns with centralized OperatorAuthService, provisions synthetic admin, and rejects conflicts."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = (tmp_path / "ops_auth_a.db").resolve()
    db_b = (tmp_path / "ops_auth_b.db").resolve()

    # 1. Conflict rejected BEFORE any input/getpass prompt or SQLite init
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_a))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_b))
    with (
        patch("builtins.input", side_effect=AssertionError("input must not be called on conflict")),
        patch("getpass.getpass", side_effect=AssertionError("getpass must not be called on conflict")),
        patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not be called on conflict")),
    ):
        with pytest.raises(DatabaseConfigurationConflictError):
            setup_operators.cmd_init_admin(
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            setup_operators.cmd_deactivate_user(
                None,
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )

    # 2. Synthetic admin provisioning under CENTRALIZED_OPERATIONAL against temp DB
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_a))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_a))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_a))

    synthetic_secret = "SyntheticAdmin!Pass987"
    inputs = iter(["synth_admin", "Synthetic Admin"])
    passwords = iter([synthetic_secret, synthetic_secret])
    with (
        patch("builtins.input", side_effect=lambda _prompt="": next(inputs)),
        patch("getpass.getpass", side_effect=lambda _prompt="": next(passwords)),
    ):
        rc = setup_operators.cmd_init_admin(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )
    assert rc == 0
    captured = capsys.readouterr().out
    assert "synth_admin" in captured
    assert synthetic_secret not in captured  # Never print passwords

    # 3. Verify identical singleton/database identity with backend.operator_auth.get_auth_service
    backend_svc = auth_mod.get_auth_service(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(backend_svc.db_path).resolve() == db_a
    admin_user = backend_svc.get_user_by_username("synth_admin")
    assert admin_user is not None
    assert admin_user.role == "admin"

    # 4. list-users works cleanly on the same centralized singleton
    rc_list = setup_operators.cmd_list_users(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert rc_list == 0
    list_out = capsys.readouterr().out
    assert "synth_admin" in list_out

    # 5. Singleton mode/path guard prevents silent fallback to legacy or another DB
    with pytest.raises(DatabaseConfigurationConflictError):
        setup_operators.cmd_list_users(db_mode=None)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_b))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_b))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_b))
    with pytest.raises(DatabaseConfigurationConflictError):
        setup_operators.cmd_list_users(
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )


# =============================================================================
# 6. Normal Legacy Defaults Preserved Across All Four CLIs
# =============================================================================


def test_all_four_cli_entry_points_preserve_legacy_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normal CLI signatures default to db_mode=None and preserve legacy precedence."""
    assert inspect.signature(run_mailbox_pilot.resolve_mailbox_pilot_db_path).parameters["db_mode"].default is None
    assert inspect.signature(run_mailbox_pilot.MailboxPilotRunner.__init__).parameters["db_mode"].default is None
    assert inspect.signature(run_mailbox_pilot.main).parameters["db_mode"].default is None

    assert inspect.signature(run_outbound_pilot.resolve_outbound_db_path).parameters["db_mode"].default is None
    assert inspect.signature(run_outbound_pilot.check_draft_eligibility).parameters["db_mode"].default is None
    assert inspect.signature(run_outbound_pilot.admit_draft_to_queue).parameters["db_mode"].default is None
    assert inspect.signature(run_outbound_pilot.get_diagnostics).parameters["db_mode"].default is None
    assert inspect.signature(run_outbound_pilot.execute_single_message_pilot).parameters["db_mode"].default is None
    assert inspect.signature(run_outbound_pilot.main).parameters["db_mode"].default is None

    assert inspect.signature(migrate_outbound_queue.resolve_migration_db_path).parameters["db_mode"].default is None
    assert inspect.signature(migrate_outbound_queue.run_migration).parameters["db_mode"].default is None
    assert inspect.signature(migrate_outbound_queue.main).parameters["db_mode"].default is None

    assert inspect.signature(setup_operators.get_setup_auth_service).parameters["db_mode"].default is None
    assert inspect.signature(setup_operators.cmd_init_admin).parameters["db_mode"].default is None
    assert inspect.signature(setup_operators.cmd_create_user).parameters["db_mode"].default is None
    assert inspect.signature(setup_operators.cmd_list_users).parameters["db_mode"].default is None
    assert inspect.signature(setup_operators.cmd_deactivate_user).parameters["db_mode"].default is None
    assert inspect.signature(setup_operators.cmd_activate_user).parameters["db_mode"].default is None
    assert inspect.signature(setup_operators.main).parameters["db_mode"].default is None

    # Verify legacy P-4 default preserved for outbound pilot and migration (ignores SALESAI_DB_PATH/CANDIDATES)
    p_other = str((tmp_path / "ignored_by_p4.db").resolve())
    assert run_outbound_pilot.resolve_outbound_db_path(
        env={"SALESAI_DB_PATH": p_other, "SALESAI_CANDIDATES_DB": p_other}
    ) == "data/sales_outreach.db"
    assert migrate_outbound_queue.resolve_migration_db_path(
        env={"SALESAI_DB_PATH": p_other, "SALESAI_CANDIDATES_DB": p_other}
    ) == "data/sales_outreach.db"
