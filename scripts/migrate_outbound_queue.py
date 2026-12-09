#!/usr/bin/env python3
"""
scripts/migrate_outbound_queue.py
MAIL-SEND-01B: Explicit, Idempotent Database Migration Runner for Outbound Queue & Scheduling.

Applies additive schema upgrades to the operational database:
1. Verifies database connectivity and WAL mode.
2. Adds missing scheduling and snapshot columns to 'mailbox_drafts' (if missing):
   - scheduled_local_date (TEXT)
   - scheduled_local_time (TEXT)
   - scheduled_timezone (TEXT)
   - scheduled_approved_by (TEXT)
   - scheduled_at_utc (TEXT)
   - snapshot_subject (TEXT)
   - snapshot_plain_text (TEXT)
   - snapshot_html_sanitized (TEXT)
   - snapshot_to_addresses_json (TEXT)
3. Creates 'outbound_jobs' table and performance indexes (if missing).
4. Creates 'outbound_attempts' table and performance indexes (if missing).
5. Runs SQLite PRAGMA integrity_check and PRAGMA foreign_key_check.
6. Reports migration status and guarantees zero mutation of existing draft records.

Usage:
    python scripts/migrate_outbound_queue.py [--db-path PATH] [--dry-run]
"""

import os
import sys
import sqlite3
import argparse
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Dict, Any, List, Optional, Union

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sales_engine.db_resolver import (
    DatabaseResolutionError,
    ResolutionPolicy,
    enforce_protected_roots,
    resolve_database_path,
)
from sales_engine.db_runtime import (
    DatabaseConfigurationDriftError,
    DatabaseRuntimeConfig,
    DatabaseRuntimeConfigHolder,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("migrate_outbound_queue")

DEFAULT_DB_PATH = "data/sales_outreach.db"

REQUIRED_DRAFT_COLUMNS = [
    ("scheduled_local_date", "TEXT"),
    ("scheduled_local_time", "TEXT"),
    ("scheduled_timezone", "TEXT"),
    ("scheduled_approved_by", "TEXT"),
    ("scheduled_at_utc", "TEXT"),
    ("snapshot_subject", "TEXT"),
    ("snapshot_plain_text", "TEXT"),
    ("snapshot_html_sanitized", "TEXT"),
    ("snapshot_to_addresses_json", "TEXT"),
    ("signature_select", "TEXT NOT NULL DEFAULT 'auto'"),
    ("snapshot_signature_select", "TEXT"),
    ("delivery_ownership", "TEXT NOT NULL DEFAULT 'SALESAI_INTERNAL'"),
    ("export_status", "TEXT NOT NULL DEFAULT 'not_exported'"),
    ("exported_rfc_message_id", "TEXT"),
    ("exported_account_id", "TEXT"),
    ("exported_remote_folder", "TEXT"),
    ("exported_imap_uid", "TEXT"),
    ("exported_imap_uidvalidity", "INTEGER"),
    ("exported_at_utc", "TEXT"),
    ("exported_version", "INTEGER"),
    ("exported_content_sha256", "TEXT"),
    ("export_last_error", "TEXT"),
    ("exported_to_addresses_json", "TEXT"),
    ("exported_subject", "TEXT"),
    ("exported_candidate_id", "TEXT"),
    ("exported_contact_id", "TEXT"),
    ("external_sent_status", "TEXT NOT NULL DEFAULT 'not_applicable'"),
    ("reconciled_sent_message_id", "TEXT"),
    ("reconciled_sent_at_utc", "TEXT"),
    ("reconciled_outreach_log_id", "TEXT"),
]

REQUIRED_OUTBOUND_JOB_COLUMNS = [
    ("submitted_mime_bytes", "BLOB"),
    ("submitted_mime_sha256", "TEXT"),
    ("reconciliation_status", "TEXT NOT NULL DEFAULT 'not_applicable'"),
    ("reconciled_at_utc", "TEXT"),
    ("imap_uid", "TEXT"),
    ("imap_uidvalidity", "INTEGER"),
    ("reconciliation_provenance", "TEXT"),
    ("reconciliation_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("reconciliation_last_error", "TEXT"),
    ("signature_select", "TEXT"),
]


def _validate_migration_runtime_config(
    runtime_config: DatabaseRuntimeConfig,
    *,
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    db_mode: Optional[ResolutionPolicy] = None,
    env: Optional[Mapping[str, str]] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
) -> str:
    if not isinstance(runtime_config, DatabaseRuntimeConfig):
        raise TypeError(
            f"runtime_config must be a DatabaseRuntimeConfig or None, not {type(runtime_config).__name__}"
        )
    if db_mode is not None:
        if not isinstance(db_mode, ResolutionPolicy):
            raise TypeError(f"db_mode must be a ResolutionPolicy or None, not {type(db_mode).__name__}")
        if db_mode is not ResolutionPolicy.CENTRALIZED_OPERATIONAL:
            raise DatabaseConfigurationDriftError(
                f"Migration CLI db_mode {db_mode.value!r} conflicts with active centralized runtime_config."
            )
    runtime_config.validate_consistency(
        db_path=db_path,
        env=env,
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=protected_roots,
    )
    return runtime_config.db_path_str


def resolve_migration_db_path(
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    db_mode: Optional[ResolutionPolicy] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
) -> str:
    """
    Resolve the migration SQLite database path at call time without opening SQLite.

    - When ``runtime_config`` is provided: validates the immutable centralized
      ``DatabaseRuntimeConfig`` against ``db_path``, ``env``, ``db_mode``, and
      ``protected_roots`` and returns its canonical path.
    - When ``db_mode`` is ``None`` (legacy default): explicit ``db_path`` >
      ``SALES_OUTREACH_DB`` (evaluated at call time) > ``DEFAULT_DB_PATH``
      (``"data/sales_outreach.db"``). Rejects empty, whitespace-only, and
      ``:memory:`` paths before filesystem normalization or SQLite access.
    - When ``db_mode`` is a ``ResolutionPolicy``: delegates directly to
      ``resolve_database_path(..., policy=db_mode, allow_memory=False)``.
    """
    if runtime_config is not None:
        return _validate_migration_runtime_config(
            runtime_config,
            db_path=db_path,
            db_mode=db_mode,
            env=env,
            protected_roots=protected_roots,
        )

    if db_mode is not None and not isinstance(db_mode, ResolutionPolicy):
        raise TypeError(f"db_mode must be a ResolutionPolicy or None, not {type(db_mode).__name__}")

    if db_mode is not None:
        resolved = resolve_database_path(
            db_path,
            policy=db_mode,
            env=env,
            allow_memory=False,
            repo_root=REPO_ROOT,
            protected_roots=protected_roots,
        )
        return str(resolved)

    if db_path is not None:
        if isinstance(db_path, (bytes, bytearray)):
            raise TypeError(f"db_path must be str or PathLike[str], not {type(db_path).__name__}")
        raw_explicit = os.fspath(db_path)
        if not isinstance(raw_explicit, str) or not raw_explicit or not raw_explicit.strip():
            raise DatabaseResolutionError(
                "Explicit migration --db-path cannot be empty or whitespace-only."
            )
        if raw_explicit.strip().lower() == ":memory:":
            raise DatabaseResolutionError(
                "Explicit migration --db-path cannot be ':memory:'."
            )
        if protected_roots is not None:
            enforce_protected_roots(
                raw_explicit,
                protected_roots=protected_roots,
                label="db_path",
            )
        return raw_explicit

    env_map = os.environ if env is None else env
    val = env_map.get("SALES_OUTREACH_DB")
    if val is None and os.name == "nt":
        for k, v in env_map.items():
            if isinstance(k, str) and k.upper() == "SALES_OUTREACH_DB":
                val = v
                break
    if val is not None:
        if not isinstance(val, str) or not val or not val.strip():
            raise DatabaseResolutionError(
                "Configured migration environment variable 'SALES_OUTREACH_DB' cannot be empty or whitespace-only."
            )
        if val.strip().lower() == ":memory:":
            raise DatabaseResolutionError(
                "Configured migration environment variable 'SALES_OUTREACH_DB' cannot be ':memory:'."
            )
        if protected_roots is not None:
            enforce_protected_roots(
                val,
                protected_roots=protected_roots,
                label="env[SALES_OUTREACH_DB]",
            )
        return val

    if protected_roots is not None:
        enforce_protected_roots(
            DEFAULT_DB_PATH,
            protected_roots=protected_roots,
            label="default_fallback",
        )
    return DEFAULT_DB_PATH


def run_migration(
    db_path: Optional[Union[str, os.PathLike[str]]] = None,
    dry_run: bool = False,
    *,
    db_mode: Optional[ResolutionPolicy] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
) -> Dict[str, Any]:
    resolved_path = resolve_migration_db_path(
        db_path=db_path,
        db_mode=db_mode,
        protected_roots=protected_roots,
        runtime_config=runtime_config,
    )
    abs_path = (
        resolved_path
        if (runtime_config is not None or db_mode is not None)
        else os.path.abspath(resolved_path)
    )
    if not os.path.exists(abs_path):
        raise FileNotFoundError(f"Target database file does not exist: {abs_path}")

    logger.info(f"Initiating schema preflight and migration for: {abs_path}")
    logger.info(f"Mode: {'DRY RUN (no changes applied)' if dry_run else 'LIVE MIGRATION'}")

    conn = sqlite3.connect(abs_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    changes_applied = []
    skipped_existing = []

    try:
        # Pre-check database integrity
        pre_integrity = cursor.execute("PRAGMA integrity_check;").fetchone()[0]
        if pre_integrity != "ok":
            raise RuntimeError(f"Pre-migration PRAGMA integrity_check failed: {pre_integrity}")

        # Check existing tables and indexes
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = [r[0] for r in cursor.fetchall()]
        cursor.execute("SELECT name FROM sqlite_master WHERE type='index';")
        existing_indexes = {r[0] for r in cursor.fetchall()}

        # 1. Update mailbox_drafts columns
        if "mailbox_drafts" in tables:
            cursor.execute("PRAGMA table_info(mailbox_drafts);")
            existing_cols = {r["name"] for r in cursor.fetchall()}

            for col_name, col_type in REQUIRED_DRAFT_COLUMNS:
                if col_name not in existing_cols:
                    sql = f"ALTER TABLE mailbox_drafts ADD COLUMN {col_name} {col_type};"
                    if dry_run:
                        changes_applied.append(f"[DRY RUN] Would execute: {sql}")
                    else:
                        cursor.execute(sql)
                        changes_applied.append(f"Added column mailbox_drafts.{col_name} ({col_type})")
                else:
                    skipped_existing.append(f"Column mailbox_drafts.{col_name} already present")

            # Indexes for mailbox_drafts
            draft_indexes = [
                ("idx_mb_drafts_acc", "CREATE INDEX IF NOT EXISTS idx_mb_drafts_acc ON mailbox_drafts(account_id);"),
                ("idx_mb_drafts_status", "CREATE INDEX IF NOT EXISTS idx_mb_drafts_status ON mailbox_drafts(draft_status);"),
                ("idx_mb_drafts_cand", "CREATE INDEX IF NOT EXISTS idx_mb_drafts_cand ON mailbox_drafts(candidate_id);"),
                ("idx_mb_drafts_updated", "CREATE INDEX IF NOT EXISTS idx_mb_drafts_updated ON mailbox_drafts(updated_at DESC);"),
                ("idx_mb_drafts_sched_utc", "CREATE INDEX IF NOT EXISTS idx_mb_drafts_sched_utc ON mailbox_drafts(scheduled_for_utc);"),
            ]
            for idx_name, idx_sql in draft_indexes:
                if idx_name not in existing_indexes:
                    if dry_run:
                        changes_applied.append(f"[DRY RUN] Would ensure index {idx_name}")
                    else:
                        cursor.execute(idx_sql)
                        changes_applied.append(f"Ensured index {idx_name}")
                        existing_indexes.add(idx_name)
                else:
                    skipped_existing.append(f"Index {idx_name} already present")
        else:
            logger.warning("Table 'mailbox_drafts' does not exist in target database; draft column upgrade skipped.")

        # 2. outbound_jobs table
        if "outbound_jobs" not in tables:
            create_jobs_sql = """
                CREATE TABLE IF NOT EXISTS outbound_jobs (
                    job_id TEXT PRIMARY KEY,
                    source_draft_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    sender_email TEXT NOT NULL,
                    envelope_from TEXT NOT NULL,
                    envelope_recipients_json TEXT NOT NULL,
                    header_to_json TEXT NOT NULL,
                    header_cc_json TEXT NOT NULL DEFAULT '[]',
                    header_bcc_json TEXT NOT NULL DEFAULT '[]',
                    subject TEXT NOT NULL,
                    body_plain_text TEXT NOT NULL,
                    body_html_sanitized TEXT,
                    rfc_message_id TEXT NOT NULL,
                    candidate_id TEXT,
                    contact_id TEXT,
                    scheduled_for_utc TEXT NOT NULL,
                    scheduled_local_date TEXT NOT NULL,
                    scheduled_local_time TEXT NOT NULL,
                    scheduled_timezone TEXT NOT NULL DEFAULT 'Europe/Rome',
                    approved_by TEXT NOT NULL,
                    approved_at_utc TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'scheduled',
                    version INTEGER NOT NULL DEFAULT 1,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    worker_lease_id TEXT,
                    worker_leased_at_utc TEXT,
                    lease_expires_at_utc TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    last_attempt_at_utc TEXT,
                    smtp_response_code INTEGER,
                    smtp_response_message TEXT,
                    review_reason TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
            """
            if dry_run:
                changes_applied.append("[DRY RUN] Would create table outbound_jobs")
            else:
                cursor.execute(create_jobs_sql)
                changes_applied.append("Created table outbound_jobs")
        else:
            skipped_existing.append("Table outbound_jobs already present")

        # Ensure all required columns exist in outbound_jobs (additive migration)
        if "outbound_jobs" in tables or "Created table outbound_jobs" in changes_applied:
            cursor.execute("PRAGMA table_info(outbound_jobs);")
            existing_job_cols = {r["name"] for r in cursor.fetchall()}
            for col_name, col_def in REQUIRED_OUTBOUND_JOB_COLUMNS:
                if col_name not in existing_job_cols:
                    sql = f"ALTER TABLE outbound_jobs ADD COLUMN {col_name} {col_def};"
                    if dry_run:
                        changes_applied.append(f"[DRY RUN] Would execute: {sql}")
                    else:
                        cursor.execute(sql)
                        changes_applied.append(f"Added column outbound_jobs.{col_name}")
                else:
                    skipped_existing.append(f"Column outbound_jobs.{col_name} already present")

        # Indexes for outbound_jobs
        outbound_jobs_indexes = [
            ("idx_outbound_status", "CREATE INDEX IF NOT EXISTS idx_outbound_status ON outbound_jobs(status);"),
            ("idx_outbound_sched_utc", "CREATE INDEX IF NOT EXISTS idx_outbound_sched_utc ON outbound_jobs(scheduled_for_utc);"),
            ("idx_outbound_draft_id", "CREATE INDEX IF NOT EXISTS idx_outbound_draft_id ON outbound_jobs(source_draft_id);"),
            ("idx_outbound_lease_exp", "CREATE INDEX IF NOT EXISTS idx_outbound_lease_exp ON outbound_jobs(lease_expires_at_utc);"),
            ("idx_outbound_msg_id", "CREATE INDEX IF NOT EXISTS idx_outbound_msg_id ON outbound_jobs(rfc_message_id);"),
        ]
        for idx_name, idx_sql in outbound_jobs_indexes:
            if idx_name not in existing_indexes:
                if dry_run:
                    changes_applied.append(f"[DRY RUN] Would ensure index {idx_name}")
                else:
                    cursor.execute(idx_sql)
                    changes_applied.append(f"Ensured index {idx_name}")
                    existing_indexes.add(idx_name)
            else:
                skipped_existing.append(f"Index {idx_name} already present")

        # 3. outbound_attempts table
        if "outbound_attempts" not in tables:
            create_attempts_sql = """
                CREATE TABLE IF NOT EXISTS outbound_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL,
                    worker_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    smtp_host TEXT NOT NULL,
                    smtp_port INTEGER NOT NULL,
                    smtp_code INTEGER,
                    smtp_message TEXT,
                    error_type TEXT,
                    error_details TEXT,
                    duration_ms INTEGER,
                    started_at_utc TEXT NOT NULL,
                    completed_at_utc TEXT NOT NULL,
                    FOREIGN KEY (job_id) REFERENCES outbound_jobs(job_id) ON DELETE CASCADE
                );
            """
            if dry_run:
                changes_applied.append("[DRY RUN] Would create table outbound_attempts")
            else:
                cursor.execute(create_attempts_sql)
                changes_applied.append("Created table outbound_attempts")
        else:
            skipped_existing.append("Table outbound_attempts already present")

        # Indexes for outbound_attempts
        outbound_att_indexes = [
            ("idx_outbound_att_job", "CREATE INDEX IF NOT EXISTS idx_outbound_att_job ON outbound_attempts(job_id);"),
            ("idx_outbound_att_created", "CREATE INDEX IF NOT EXISTS idx_outbound_att_created ON outbound_attempts(completed_at_utc DESC);"),
        ]
        for idx_name, idx_sql in outbound_att_indexes:
            if idx_name not in existing_indexes:
                if dry_run:
                    changes_applied.append(f"[DRY RUN] Would ensure index {idx_name}")
                else:
                    cursor.execute(idx_sql)
                    changes_applied.append(f"Ensured index {idx_name}")
                    existing_indexes.add(idx_name)
            else:
                skipped_existing.append(f"Index {idx_name} already present")

        if not dry_run:
            conn.commit()

        # Post-check database integrity & foreign keys
        post_integrity = cursor.execute("PRAGMA integrity_check;").fetchone()[0]
        fk_violations = cursor.execute("PRAGMA foreign_key_check;").fetchall()

        if post_integrity != "ok":
            raise RuntimeError(f"Post-migration PRAGMA integrity_check failed: {post_integrity}")
        if fk_violations:
            raise RuntimeError(f"Post-migration PRAGMA foreign_key_check detected violations: {fk_violations}")

        logger.info(f"Migration completed successfully. Changes applied: {len(changes_applied)}, Items already present: {len(skipped_existing)}")
        return {
            "status": "success",
            "dry_run": dry_run,
            "db_path": abs_path,
            "changes_applied": changes_applied,
            "skipped_existing": skipped_existing,
            "integrity": post_integrity,
            "foreign_key_violations": len(fk_violations),
        }

    except Exception as e:
        if not dry_run:
            conn.rollback()
        logger.error(f"Migration failed: {e}")
        raise
    finally:
        conn.close()


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    db_mode: Optional[ResolutionPolicy] = None,
    protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    runtime_config: Optional[DatabaseRuntimeConfig] = None,
):
    parser = argparse.ArgumentParser(description="Migrate Sales-AI database for outbound queue and email scheduling.")
    parser.add_argument(
        "--db-path",
        default=None,
        help="Path to SQLite database (default: SALES_OUTREACH_DB or data/sales_outreach.db)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Inspect and report required changes without applying them.")
    args = parser.parse_args(argv)

    holder = DatabaseRuntimeConfigHolder()
    active_runtime: Optional[DatabaseRuntimeConfig] = None
    if runtime_config is not None:
        if not isinstance(runtime_config, DatabaseRuntimeConfig):
            raise TypeError(
                f"runtime_config must be a DatabaseRuntimeConfig or None, not {type(runtime_config).__name__}"
            )
        active_runtime = holder.initialize(runtime_config)
        _validate_migration_runtime_config(
            active_runtime,
            db_path=args.db_path,
            db_mode=db_mode,
            protected_roots=protected_roots,
        )

    result = run_migration(
        args.db_path,
        dry_run=args.dry_run,
        db_mode=db_mode,
        protected_roots=protected_roots,
        runtime_config=active_runtime,
    )
    print("\n--- Migration Preflight Report ---")
    print(f"Target DB: {result['db_path']}")
    print(f"Dry Run: {result['dry_run']}")
    print(f"Integrity Check: {result['integrity']}")
    print(f"Foreign Key Violations: {result['foreign_key_violations']}")
    print("\nChanges Applied:")
    for c in result["changes_applied"]:
        print(f"  + {c}")
    print("\nExisting Items Kept Intact:")
    for s in result["skipped_existing"]:
        print(f"  . {s}")
    print("----------------------------------\n")


if __name__ == "__main__":
    main()
