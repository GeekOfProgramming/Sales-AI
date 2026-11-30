"""
tests/test_cli_db_runtime_composition.py
DB-FINAL-B5C focused contract tests for coordinated CLI and background-worker
`DatabaseRuntimeConfig` composition.

Covers all 6 primary CLI entry points and both core background workers:
- sales_engine/discovery_v2/run.py
- scripts/run_mailbox_pilot.py
- scripts/run_outbound_pilot.py
- scripts/setup_operators.py
- scripts/migrate_outbound_queue.py
- scripts/backup_manager.py
- sales_engine/inbox/scheduled_sync.py (ScheduledSyncRunner)
- sales_engine/sending/outbound_worker.py (OutboundWorker)

Runs completely offline with synthetic temporary SQLite databases only.
Never accesses operational databases, DPAPI stores, Task Scheduler, or live IMAP/SMTP.
"""

from __future__ import annotations

import json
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
from sales_engine.db_runtime import (
    DatabaseConfigurationDriftError,
    resolve_database_runtime_config,
)
from sales_engine.discovery_v2 import run as discovery_run
from sales_engine.discovery_v2.bridges import SuppressionLookupError
from sales_engine.discovery_v2.db_path import DiscoveryDbMode
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.scheduled_sync import ScheduledSyncRunner
from sales_engine.sending.outbound_worker import OutboundWorker
from scripts import (
    backup_manager,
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
def _clean_env_and_auth(monkeypatch: pytest.MonkeyPatch):
    _clear_db_env(monkeypatch)
    _reset_auth_singleton()
    yield
    _reset_auth_singleton()


def _create_minimal_sales_db(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mailbox_drafts (
                draft_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                sender_email TEXT NOT NULL,
                to_addresses_json TEXT NOT NULL,
                cc_addresses_json TEXT DEFAULT '[]',
                bcc_addresses_json TEXT DEFAULT '[]',
                subject TEXT NOT NULL,
                body_plain_text TEXT NOT NULL,
                body_html_sanitized TEXT,
                draft_status TEXT NOT NULL DEFAULT 'draft',
                candidate_id TEXT,
                contact_id TEXT,
                scheduled_for_utc TEXT,
                updated_at TEXT NOT NULL DEFAULT '2026-01-01T00:00:00Z'
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS suppression_list (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT,
                company_domain TEXT,
                reason TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO suppression_list (email, company_domain, reason) VALUES (?, ?, ?)",
            ("blocked@suppressed.example", "suppressed.example", "dnc_test"),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _make_centralized_runtime(
    db_path: Path,
    *,
    protected_roots: list[Path],
    env: dict[str, str] | None = None,
):
    return resolve_database_runtime_config(
        db_path=db_path,
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        env={} if env is None else env,
        protected_roots=protected_roots,
    )


# =============================================================================
# 1. Cross-CLI & Worker Centralized Composition, Normalization, and Env Pinning
# =============================================================================


def test_all_six_clis_and_workers_share_canonical_identity_under_runtime_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All 6 CLIs and 2 core workers compose one canonical DB identity under CENTRALIZED_OPERATIONAL."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = _create_minimal_sales_db((tmp_path / "unified_ops.db").resolve())
    backup_dest = (tmp_path / "backups_out").resolve()
    monkeypatch.setenv("SALES_OUTREACH_DB", str(target_db))

    cfg = _make_centralized_runtime(
        target_db,
        protected_roots=[fake_op_data],
        env={"SALES_OUTREACH_DB": str(target_db)},
    )

    # 1. Discovery CLI
    d_store, d_reg, d_clf, d_eng, d_bridge = discovery_run.get_cli_services(runtime_config=cfg)
    assert Path(d_store.db_path).resolve() == target_db
    assert Path(d_reg.db_path).resolve() == target_db
    assert Path(d_clf.suppression_store.db_path).resolve() == target_db
    assert d_clf.suppression_store._is_centralized is True
    assert d_eng.store is d_store
    assert d_eng.registry is d_reg
    assert d_bridge.store is d_store

    # 2. Mailbox CLI + ScheduledSyncRunner
    with patch.object(run_mailbox_pilot, "MailboxCredentialStore", return_value=MagicMock()):
        mb_runner = run_mailbox_pilot.MailboxPilotRunner(runtime_config=cfg)
        sched_runner = ScheduledSyncRunner(
            mailbox_repo=mb_runner.repo,
            credential_store=mb_runner.cred_store,
            runtime_config=cfg,
        )
    assert Path(mb_runner.db_path).resolve() == target_db
    assert Path(mb_runner.repo.db_path).resolve() == target_db
    assert Path(sched_runner.repo.db_path).resolve() == target_db
    assert Path(sched_runner.orchestrator.reconciliation_service.cand_store.db_path).resolve() == target_db
    assert Path(sched_runner.orchestrator.reconciliation_service.review_store.db_path).resolve() == target_db

    # 3. Outbound CLI + OutboundWorker
    out_db = run_outbound_pilot.resolve_outbound_db_path(runtime_config=cfg)
    out_auth = run_outbound_pilot.get_outbound_auth_service(runtime_config=cfg)
    worker = OutboundWorker(
        smtp_adapter=MagicMock(),
        runtime_config=cfg,
    )
    assert Path(out_db).resolve() == target_db
    assert Path(out_auth.db_path).resolve() == target_db
    assert Path(worker.db_path).resolve() == target_db
    assert Path(worker.queue_store.db_path).resolve() == target_db
    assert Path(worker.safeguards.db_path).resolve() == target_db
    assert Path(worker.repo.db_path).resolve() == target_db

    # 4. Operator Setup CLI (reuses auth singleton safely on same canonical target)
    setup_auth = setup_operators.get_setup_auth_service(runtime_config=cfg)
    assert setup_auth is out_auth
    assert Path(setup_auth.db_path).resolve() == target_db

    # 5. Migration CLI (dry-run preserves schema without mutating DB)
    mig_res = migrate_outbound_queue.run_migration(dry_run=True, runtime_config=cfg)
    assert mig_res["status"] == "success"
    assert mig_res["dry_run"] is True
    assert Path(mig_res["db_path"]).resolve() == target_db

    # 6. Backup CLI (primary source from runtime_config, destination kept separate)
    rc = backup_manager.cmd_backup(
        mode="manual",
        dest_dir=backup_dest,
        json_output=True,
        runtime_config=cfg,
    )
    assert rc == 0
    created_backups = list(backup_dest.glob("manual_unified_ops_backup_*.db"))
    assert len(created_backups) == 1


def test_runtime_config_preserves_pinned_identity_after_env_unset_or_empty_and_equivalent_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pinned canonical DB identity survives env removal/empty string and equivalent normalized spellings."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    sub = tmp_path / "pin_dir"
    target_db = _create_minimal_sales_db((sub / "pinned.db").resolve())
    monkeypatch.setenv("SALES_OUTREACH_DB", str(target_db))

    cfg = _make_centralized_runtime(
        target_db,
        protected_roots=[fake_op_data],
        env={"SALES_OUTREACH_DB": str(target_db)},
    )

    # 1. Remove env var completely and set empty string -> pinned identity remains active
    monkeypatch.delenv("SALES_OUTREACH_DB", raising=False)
    monkeypatch.setenv("SALESAI_DB_PATH", "")
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", "")

    d_store, d_reg, d_clf, _, _ = discovery_run.get_cli_services(runtime_config=cfg)
    assert Path(d_store.db_path).resolve() == target_db
    assert Path(d_reg.db_path).resolve() == target_db
    assert Path(d_clf.suppression_store.db_path).resolve() == target_db

    with patch.object(run_mailbox_pilot, "MailboxCredentialStore", return_value=MagicMock()):
        mb = run_mailbox_pilot.MailboxPilotRunner(runtime_config=cfg)
    assert Path(mb.db_path).resolve() == target_db
    assert Path(run_outbound_pilot.resolve_outbound_db_path(runtime_config=cfg)).resolve() == target_db
    assert Path(migrate_outbound_queue.resolve_migration_db_path(runtime_config=cfg)).resolve() == target_db
    assert Path(setup_operators.get_setup_auth_service(runtime_config=cfg).db_path).resolve() == target_db
    assert Path(OutboundWorker(smtp_adapter=MagicMock(), runtime_config=cfg).db_path).resolve() == target_db

    # 2. Equivalent normalized path spelling (forward slashes, '..', Windows casing) accepted cleanly
    equiv_traversal = str(sub / "nested" / ".." / "pinned.db")
    equiv_slashes = str(target_db).replace("\\", "/")
    if os.name == "nt":
        equiv_slashes = equiv_slashes.lower()
    monkeypatch.setenv("SALESAI_DB_PATH", equiv_slashes)

    assert Path(
        run_mailbox_pilot.resolve_mailbox_pilot_db_path(
            db_path=equiv_traversal,
            runtime_config=cfg,
        )
    ).resolve() == target_db
    assert Path(
        run_outbound_pilot.resolve_outbound_db_path(
            db_path=equiv_traversal,
            runtime_config=cfg,
        )
    ).resolve() == target_db
    assert Path(
        migrate_outbound_queue.resolve_migration_db_path(
            db_path=equiv_traversal,
            runtime_config=cfg,
        )
    ).resolve() == target_db
    d_store2, _, _, _, _ = discovery_run.get_cli_services(db_path=equiv_traversal, runtime_config=cfg)
    assert Path(d_store2.db_path).resolve() == target_db


# =============================================================================
# 2. Fail-Closed Rejection Before Side Effects (Conflicts, Drift, Protected, Unsafe)
# =============================================================================


def test_conflicts_env_drift_protected_roots_and_unsafe_paths_fail_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit CLI conflict, env drift, protected roots, and unsafe paths fail before SQLite/mkdir/DPAPI."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = (tmp_path / "primary_a.db").resolve()
    db_b = (tmp_path / "other_b.db").resolve()
    op_db = fake_op_data / "sales_outreach.db"

    cfg = _make_centralized_runtime(db_a, protected_roots=[fake_op_data])

    def _no_side_effects():
        return (
            patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run")),
            patch("pathlib.Path.mkdir", side_effect=AssertionError("mkdir must not run")),
            patch.object(
                run_mailbox_pilot,
                "MailboxCredentialStore",
                side_effect=AssertionError("MailboxCredentialStore must not run"),
            ),
            patch.object(
                run_outbound_pilot,
                "MailboxCredentialStore",
                side_effect=AssertionError("MailboxCredentialStore must not run"),
            ),
            patch("builtins.input", side_effect=AssertionError("input() must not run")),
        )

    # A. Explicit CLI path conflicting with runtime_config
    p1, p2, p3, p4, p5 = _no_side_effects()
    with p1, p2, p3, p4, p5:
        with pytest.raises(DatabaseConfigurationDriftError):
            discovery_run.main(["--db", str(db_b), "sources"], runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            run_mailbox_pilot.main(["--db-path", str(db_b), "check"], runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            run_outbound_pilot.main(["--db-path", str(db_b), "status"], runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            migrate_outbound_queue.main(["--db-path", str(db_b), "--dry-run"], runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            setup_operators.main(["list-users"], db_path=db_b, runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            backup_manager.cmd_backup(
                mode="manual",
                dest_dir=tmp_path / "bk",
                source_db_path=db_b,
                runtime_config=cfg,
            )
        with pytest.raises(DatabaseConfigurationDriftError):
            OutboundWorker(db_path=db_b, smtp_adapter=MagicMock(), runtime_config=cfg)
        mismatched_repo = MagicMock()
        mismatched_repo.db_path = str(db_b)
        with pytest.raises(DatabaseConfigurationDriftError):
            ScheduledSyncRunner(
                mailbox_repo=mismatched_repo,
                credential_store=MagicMock(),
                runtime_config=cfg,
            )

    # B. Runtime environment drift after config initialization
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_b))
    p1, p2, p3, p4, p5 = _no_side_effects()
    with p1, p2, p3, p4, p5:
        with pytest.raises(DatabaseConfigurationDriftError):
            discovery_run.get_cli_services(runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            run_mailbox_pilot.MailboxPilotRunner(runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            run_outbound_pilot.get_diagnostics(runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            migrate_outbound_queue.run_migration(dry_run=True, runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            setup_operators.cmd_deactivate_user(runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            backup_manager.cmd_backup(mode="manual", dest_dir=tmp_path / "bk", runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            OutboundWorker(smtp_adapter=MagicMock(), runtime_config=cfg)
    _clear_db_env(monkeypatch)

    # C. Protected root violation via extra protected_roots or backup dest_dir
    p1, p2, p3, p4, p5 = _no_side_effects()
    with p1, p2, p3, p4, p5:
        with pytest.raises(ProtectedDatabasePathError):
            discovery_run.get_cli_services(runtime_config=cfg, protected_roots=[tmp_path])
        with pytest.raises(ProtectedDatabasePathError):
            run_mailbox_pilot.MailboxPilotRunner(runtime_config=cfg, protected_roots=[tmp_path])
        with pytest.raises(ProtectedDatabasePathError):
            run_outbound_pilot.get_diagnostics(runtime_config=cfg, protected_roots=[tmp_path])
        with pytest.raises(ProtectedDatabasePathError):
            migrate_outbound_queue.run_migration(dry_run=True, runtime_config=cfg, protected_roots=[tmp_path])
        with pytest.raises(ProtectedDatabasePathError):
            setup_operators.get_setup_auth_service(runtime_config=cfg, protected_roots=[tmp_path])
        with pytest.raises(ProtectedDatabasePathError):
            backup_manager.cmd_backup(
                mode="manual",
                dest_dir=fake_op_data / "backups",
                runtime_config=cfg,
            )
        with pytest.raises(ProtectedDatabasePathError):
            run_mailbox_pilot.resolve_mailbox_pilot_db_path(db_path=op_db, runtime_config=cfg)

    # D. Unsafe paths & :memory:
    for unsafe in (":memory:", "file:bad.db?mode=ro", r"\\server\share\bad.db", "   ", ""):
        p1, p2, p3, p4, p5 = _no_side_effects()
        with p1, p2, p3, p4, p5:
            with pytest.raises(DatabaseResolutionError):
                discovery_run.get_cli_services(db_path=unsafe, runtime_config=cfg)
            with pytest.raises(DatabaseResolutionError):
                run_mailbox_pilot.MailboxPilotRunner(db_path=unsafe, runtime_config=cfg)
            with pytest.raises(DatabaseResolutionError):
                run_outbound_pilot.resolve_outbound_db_path(db_path=unsafe, runtime_config=cfg)
            with pytest.raises(DatabaseResolutionError):
                migrate_outbound_queue.resolve_migration_db_path(db_path=unsafe, runtime_config=cfg)
            with pytest.raises(DatabaseResolutionError):
                setup_operators.get_setup_auth_service(db_path=unsafe, runtime_config=cfg)
            with pytest.raises(DatabaseResolutionError):
                OutboundWorker(db_path=unsafe, smtp_adapter=MagicMock(), runtime_config=cfg)

    # E. Non-centralized runtime_config policy & incompatible db_mode fail closed
    legacy_cfg = resolve_database_runtime_config(
        db_path=db_a,
        policy=ResolutionPolicy.LEGACY_COMPATIBLE,
        env={},
        protected_roots=[fake_op_data],
    )
    strict_cfg = resolve_database_runtime_config(
        db_path=db_a,
        policy=ResolutionPolicy.STRICT_EXPLICIT,
        env={},
        protected_roots=[fake_op_data],
    )
    p1, p2, p3, p4, p5 = _no_side_effects()
    with p1, p2, p3, p4, p5:
        for bad_cfg in (legacy_cfg, strict_cfg):
            with pytest.raises(DatabaseConfigurationDriftError):
                discovery_run.get_cli_services(runtime_config=bad_cfg)
            with pytest.raises(DatabaseConfigurationDriftError):
                run_mailbox_pilot.MailboxPilotRunner(runtime_config=bad_cfg)
            with pytest.raises(DatabaseConfigurationDriftError):
                run_outbound_pilot.resolve_outbound_db_path(runtime_config=bad_cfg)
            with pytest.raises(DatabaseConfigurationDriftError):
                migrate_outbound_queue.resolve_migration_db_path(runtime_config=bad_cfg)
            with pytest.raises(DatabaseConfigurationDriftError):
                setup_operators.get_setup_auth_service(runtime_config=bad_cfg)
            with pytest.raises(DatabaseConfigurationDriftError):
                backup_manager.cmd_backup(mode="manual", dest_dir=tmp_path / "bk", runtime_config=bad_cfg)
            with pytest.raises(DatabaseConfigurationDriftError):
                OutboundWorker(smtp_adapter=MagicMock(), runtime_config=bad_cfg)

        # Incompatible db_mode alongside valid centralized runtime_config
        with pytest.raises(DatabaseConfigurationDriftError):
            discovery_run.get_cli_services(db_mode=DiscoveryDbMode.CENTRALIZED_STRICT, runtime_config=cfg)
        with pytest.raises(DatabaseConfigurationDriftError):
            run_mailbox_pilot.resolve_mailbox_pilot_db_path(
                db_mode=ResolutionPolicy.LEGACY_COMPATIBLE,
                runtime_config=cfg,
            )
        with pytest.raises(DatabaseConfigurationDriftError):
            run_outbound_pilot.resolve_outbound_db_path(
                db_mode=ResolutionPolicy.STRICT_EXPLICIT,
                runtime_config=cfg,
            )
        with pytest.raises(DatabaseConfigurationDriftError):
            migrate_outbound_queue.resolve_migration_db_path(
                db_mode=ResolutionPolicy.LEGACY_COMPATIBLE,
                runtime_config=cfg,
            )
        with pytest.raises(DatabaseConfigurationDriftError):
            setup_operators.get_setup_auth_service(
                db_mode=BackendDbMode.LEGACY_P1,
                runtime_config=cfg,
            )
        with pytest.raises(DatabaseConfigurationDriftError):
            backup_manager.cmd_backup(
                mode="manual",
                dest_dir=tmp_path / "bk",
                db_mode=ResolutionPolicy.LEGACY_COMPATIBLE,
                runtime_config=cfg,
            )


# =============================================================================
# 3. Entry-Point-Specific Invariants & Background Worker Runtime Drift Guards
# =============================================================================


def test_discovery_cli_propagates_centralized_suppression_policy_and_protected_roots(
    tmp_path: Path,
) -> None:
    """Discovery CLI propagates centralized mode + protected_roots into Phase9AuthorityBridge."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = _create_minimal_sales_db((tmp_path / "disc_supp.db").resolve())
    cfg = _make_centralized_runtime(target_db, protected_roots=[fake_op_data])

    _, _, clf, _, _ = discovery_run.get_cli_services(runtime_config=cfg)
    bridge = clf.suppression_store
    assert bridge._is_centralized is True
    assert Path(bridge.db_path).resolve() == target_db
    # Real suppression check works against synthetic SQLite table
    assert bridge.is_suppressed(email="blocked@suppressed.example") is True
    assert bridge.is_suppressed(domain="suppressed.example") is True
    assert bridge.is_suppressed(domain="clean-company.example") is False

    # Verify db_mode and protected_roots are explicitly forwarded to Phase9AuthorityBridge
    with patch("sales_engine.discovery_v2.bridges.Phase9AuthorityBridge") as mock_bridge_cls:
        discovery_run.get_cli_services(runtime_config=cfg)
        mock_bridge_cls.assert_called_once_with(
            db_path=str(target_db),
            db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=(fake_op_data.resolve(),),
        )

    # Centralized missing DB fails closed without creating any empty DB file
    missing_db = (tmp_path / "missing_supp" / "absent.db").resolve()
    missing_cfg = _make_centralized_runtime(missing_db, protected_roots=[fake_op_data])
    with (
        patch.object(discovery_run, "CandidateStore") as mock_store_cls,
        patch.object(discovery_run, "SourceRegistry"),
    ):
        mock_store = MagicMock()
        mock_store.db_path = str(missing_db)
        mock_store_cls.return_value = mock_store
        _, _, missing_clf, _, _ = discovery_run.get_cli_services(runtime_config=missing_cfg)
        with pytest.raises(SuppressionLookupError):
            missing_clf.suppression_store.is_suppressed(domain="any.example")
        assert not missing_db.exists()
        assert not missing_db.parent.exists()


def test_discovery_cli_main_runs_sources_under_runtime_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Discovery CLI main() executes cleanly under centralized runtime_config."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = _create_minimal_sales_db((tmp_path / "disc_main.db").resolve())
    cfg = _make_centralized_runtime(target_db, protected_roots=[fake_op_data])

    rc = discovery_run.main(["sources"], runtime_config=cfg)
    assert rc == 0
    captured = capsys.readouterr()
    assert "Success/Fail" in captured.out


def test_mailbox_cli_and_scheduled_sync_worker_runtime_drift_fails_before_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Mailbox CLI offline commands work under runtime_config; ScheduledSyncRunner detects drift before lock."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = _create_minimal_sales_db((tmp_path / "mb_worker.db").resolve())
    drift_db = (tmp_path / "drift_other.db").resolve()
    cfg = _make_centralized_runtime(target_db, protected_roots=[fake_op_data])

    fake_creds = MagicMock()
    fake_creds.list_configured_refs.return_value = ["win_cred_acc_info_com"]

    with patch.object(run_mailbox_pilot, "MailboxCredentialStore", return_value=fake_creds):
        with pytest.raises(SystemExit) as exc_info:
            run_mailbox_pilot.main(["--json", "check"], runtime_config=cfg)
        assert exc_info.value.code == 0
        payload = json.loads(capsys.readouterr().out)
        assert Path(payload["database_path"]).resolve() == target_db
        assert payload["safety_passed"] is True

        repo = MailboxRepository(
            db_path=cfg.db_path_str,
            auto_migrate=False,
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=cfg.protected_roots,
        )
        sched = ScheduledSyncRunner(
            mailbox_repo=repo,
            credential_store=fake_creds,
            lock_dir=str(tmp_path),
            runtime_config=cfg,
        )
        # Introduce env drift after construction -> execute_scheduled_sync fails BEFORE creating lockfile
        monkeypatch.setenv("SALES_OUTREACH_DB", str(drift_db))
        with pytest.raises(DatabaseConfigurationDriftError):
            sched.execute_scheduled_sync(dry_run=True)
        assert not (tmp_path / ".mailbox_sync.lock").exists()


def test_outbound_cli_and_worker_preserve_safeguards_migration_and_no_verify_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Outbound CLI & OutboundWorker compose runtime_config, preserve safeguards, and keep verify_operator absent."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = _create_minimal_sales_db((tmp_path / "outbound_comp.db").resolve())
    drift_db = (tmp_path / "outbound_drift.db").resolve()
    cfg = _make_centralized_runtime(target_db, protected_roots=[fake_op_data])

    # Confirm verify_operator was not reintroduced
    outbound_src = (_DEFAULT_REPO_ROOT / "scripts" / "run_outbound_pilot.py").read_text(encoding="utf-8")
    assert "verify_operator" not in outbound_src

    # 1. migrate-schema dry-run through outbound CLI propagates runtime_config
    run_outbound_pilot.main(["migrate-schema", "--dry-run"], runtime_config=cfg)
    out_mig = capsys.readouterr().out
    assert str(target_db) in out_mig
    assert "Dry Run Mode:           True" in out_mig

    # 2. Live migration then status diagnostics through outbound CLI (auto_apply_schema=False)
    mig_res = migrate_outbound_queue.run_migration(dry_run=False, runtime_config=cfg)
    assert mig_res["status"] == "success"
    fake_creds = MagicMock()
    fake_creds.list_configured_refs.return_value = []
    fake_creds.get_credential.return_value = None
    with patch.object(run_outbound_pilot, "MailboxCredentialStore", return_value=fake_creds):
        diag = run_outbound_pilot.get_diagnostics(runtime_config=cfg)
    assert Path(diag["database_path"]).resolve() == target_db
    assert diag["gates"]["live_transmission_permitted"] is False
    assert diag["queue_summary"]["total_jobs"] == 0

    # 3. OutboundWorker stays disabled by default and detects env drift before claiming jobs
    worker = OutboundWorker(smtp_adapter=MagicMock(), runtime_config=cfg)
    res_disabled = worker.process_batch()
    assert res_disabled["status"] == "disabled"
    assert res_disabled["processed"] == 0

    monkeypatch.setenv("SALESAI_DB_PATH", str(drift_db))
    with pytest.raises(DatabaseConfigurationDriftError):
        worker.process_batch()


def test_setup_operators_cli_singleton_compatibility_and_main_execution(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Operator setup CLI shares auth singleton cleanly and blocks conflicting rebind."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = _create_minimal_sales_db((tmp_path / "ops_auth_a.db").resolve())
    db_b = _create_minimal_sales_db((tmp_path / "ops_auth_b.db").resolve())
    cfg_a = _make_centralized_runtime(db_a, protected_roots=[fake_op_data])
    cfg_b = _make_centralized_runtime(db_b, protected_roots=[fake_op_data])

    with pytest.raises(SystemExit) as exc_info:
        setup_operators.main(["list-users"], runtime_config=cfg_a)
    assert exc_info.value.code == 0
    assert "No user accounts found" in capsys.readouterr().out

    # Conflicting singleton rebind to a different centralized DB fails closed
    with pytest.raises(DatabaseConfigurationConflictError):
        setup_operators.get_setup_auth_service(runtime_config=cfg_b)


def test_backup_cli_keeps_destination_and_verify_restore_independent_of_primary_runtime(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Backup CLI uses runtime_config for source DB only; dest_dir and verify-restore stay decoupled."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    source_db = _create_minimal_sales_db((tmp_path / "backup_src.db").resolve())
    dest_dir = (tmp_path / "external_backup_dir").resolve()
    cfg = _make_centralized_runtime(source_db, protected_roots=[fake_op_data])

    with pytest.raises(SystemExit) as exc_backup:
        backup_manager.main(
            ["manual", "--dest", str(dest_dir), "--json"],
            runtime_config=cfg,
        )
    assert exc_backup.value.code == 0
    backup_payload = json.loads(capsys.readouterr().out)
    assert backup_payload["success"] is True
    assert Path(backup_payload["source_db_path"]).resolve() == source_db
    backup_file = Path(backup_payload["backup_path"]).resolve()
    assert backup_file.parent == dest_dir
    assert backup_file.is_file()

    # verify-restore operates strictly on explicit --backup file in disposable clone
    # even when runtime_config points to a different primary DB path
    other_primary = (tmp_path / "unrelated_primary.db").resolve()
    other_cfg = _make_centralized_runtime(other_primary, protected_roots=[fake_op_data])
    with pytest.raises(SystemExit) as exc_restore:
        backup_manager.main(
            ["verify-restore", "--backup", str(backup_file), "--json"],
            runtime_config=other_cfg,
        )
    assert exc_restore.value.code == 0
    restore_stdout = capsys.readouterr().out
    restore_payload = json.loads(restore_stdout[restore_stdout.index("{") :])
    assert restore_payload["success"] is True
    assert restore_payload["integrity_status"] == "ok"
    assert not other_primary.exists()


def test_legacy_cli_and_worker_defaults_unchanged_without_runtime_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without runtime_config, all 6 CLIs and 2 workers preserve historical legacy behavior."""
    db_out = (tmp_path / "legacy_out.db").resolve()
    db_db = (tmp_path / "legacy_db.db").resolve()
    db_cand = (tmp_path / "legacy_cand.db").resolve()
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_out))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_cand))

    # P-4 legacy (Outbound & Migration): SALES_OUTREACH_DB wins even with conflicting SALESAI_*
    assert Path(run_outbound_pilot.resolve_outbound_db_path()).resolve() == db_out
    assert Path(migrate_outbound_queue.resolve_migration_db_path()).resolve() == db_out

    # P-1 legacy (Mailbox): SALES_OUTREACH_DB wins even with conflicting SALESAI_*
    assert Path(run_mailbox_pilot.resolve_mailbox_pilot_db_path()).resolve() == db_out

    # P-3 legacy (Discovery CLI): SALESAI_DB_PATH > SALESAI_CANDIDATES_DB > SALES_OUTREACH_DB
    with (
        patch.object(discovery_run, "CandidateStore") as mock_cs,
        patch.object(discovery_run, "SourceRegistry") as mock_sr,
        patch("sales_engine.discovery_v2.bridges.Phase9AuthorityBridge") as mock_br,
    ):
        mock_cs.return_value.db_path = str(db_db)
        discovery_run.get_cli_services()
        mock_cs.assert_called_once_with(db_path=str(db_db))
        mock_sr.assert_called_once_with()
        mock_br.assert_called_once_with(db_path=str(db_db))

    # Legacy OutboundWorker accepts explicit db_path with runtime_config=None
    legacy_db = _create_minimal_sales_db((tmp_path / "legacy_worker.db").resolve())
    worker = OutboundWorker(db_path=str(legacy_db), smtp_adapter=MagicMock())
    assert worker.runtime_config is None
    assert Path(worker.db_path).resolve() == legacy_db

    # Legacy ScheduledSyncRunner accepts mailbox_repo with runtime_config=None
    repo = MailboxRepository(db_path=str(legacy_db), auto_migrate=False)
    sched = ScheduledSyncRunner(mailbox_repo=repo, credential_store=MagicMock())
    assert sched.runtime_config is None


def test_workers_enforce_mid_batch_drift_guards_and_cwd_relative_injected_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-batch env drift blocks second account IMAP sync (releasing lock) and blocks SMTP send."""
    from datetime import datetime, timezone
    from sales_engine.sending.outbound_models import OutboundQueueJob, OutboundWorkerConfig

    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    work_dir = tmp_path / "cwd_worker"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)

    target_db = _create_minimal_sales_db((work_dir / "rel_worker.db").resolve())
    drift_db = (tmp_path / "drifted_mid_batch.db").resolve()
    cfg = _make_centralized_runtime(target_db, protected_roots=[fake_op_data])

    # 1. CWD-relative injected MailboxRepository matches CWD resolution (not repo_root)
    rel_repo = MailboxRepository(db_path="rel_worker.db", auto_migrate=False)
    mock_orch = MagicMock()
    mock_orch.repo = rel_repo
    call_count = {"n": 0}

    def _sync_side_effect(**kwargs):
        call_count["n"] += 1
        # Introduce env drift after account 1 before account 2 begins
        monkeypatch.setenv("SALES_OUTREACH_DB", str(drift_db))
        return {"total_messages_ingested": 0, "total_messages_deferred": 0, "errors": []}

    mock_orch.sync_account_folders.side_effect = _sync_side_effect
    fake_acc_1 = MagicMock(account_id="acc_info_com", email_address="info@pybim.com", is_enabled=True)
    fake_acc_2 = MagicMock(account_id="acc_info_it", email_address="info@pybim.it", is_enabled=True)

    sched = ScheduledSyncRunner(
        mailbox_repo=rel_repo,
        credential_store=MagicMock(),
        sync_orchestrator=mock_orch,
        lock_dir=str(work_dir),
        runtime_config=cfg,
    )
    with patch.object(rel_repo, "get_account", side_effect=[fake_acc_1, fake_acc_2]):
        with pytest.raises(DatabaseConfigurationDriftError):
            sched.execute_scheduled_sync(dry_run=True)
    assert call_count["n"] == 1
    assert not (work_dir / ".mailbox_sync.lock").exists()

    # 2. OutboundWorker mid-batch drift blocks irreversible SMTP send_message()
    _clear_db_env(monkeypatch)
    migrate_outbound_queue.run_migration(dry_run=False, runtime_config=cfg)
    mock_smtp = MagicMock()
    mock_smtp.host = "smtp.test"
    mock_smtp.port = 465
    worker = OutboundWorker(
        config=OutboundWorkerConfig(enabled=True, authorized_accounts=["info@pybim.com"]),
        smtp_adapter=mock_smtp,
        runtime_config=cfg,
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    fake_job = OutboundQueueJob(
        job_id="job_drift_test",
        source_draft_id="drf_1",
        account_id="acc_info_com",
        sender_email="info@pybim.com",
        envelope_from="info@pybim.com",
        envelope_recipients_json='["client@example.com"]',
        header_to_json='["client@example.com"]',
        header_cc_json="[]",
        header_bcc_json="[]",
        subject="Test Subject",
        body_plain_text="Clean body",
        body_html_sanitized=None,
        rfc_message_id="<drift-test@pybim.com>",
        scheduled_for_utc=now_iso,
        scheduled_local_date="2026-11-30",
        scheduled_local_time="12:00",
        scheduled_timezone="Europe/Rome",
        approved_by="admin",
        approved_at_utc=now_iso,
        status="scheduled",
        idempotency_key="idem_drift_test",
        submitted_mime_bytes=b"From: info@pybim.com\r\nTo: client@example.com\r\nSubject: Test\r\n\r\nClean body",
    )
    fake_acc_rec = MagicMock(credential_ref="win_cred_acc_info_com")

    def _get_acc_then_drift(_acc_id):
        monkeypatch.setenv("SALESAI_DB_PATH", str(drift_db))
        return fake_acc_rec

    with (
        patch.object(worker.safeguards, "validate_sender"),
        patch.object(worker.safeguards, "check_suppression"),
        patch.object(worker.repo, "get_account", side_effect=_get_acc_then_drift),
    ):
        with pytest.raises(DatabaseConfigurationDriftError):
            worker._process_single_job(
                job=fake_job,
                current_dt=datetime.now(timezone.utc),
                is_live_enabled=False,
                custom_server=MagicMock(),
            )
    mock_smtp.send_message.assert_not_called()
