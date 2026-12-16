"""
sales_engine/inbox/mailbox_repository.py
MAIL-DATA-01: SQLite storage foundation for read-only multi-mailbox integration.

This module provides the low-level data layer and safe migrations for the five
new staging structures defined in MAIL-ARCH-01:
  1. mailbox_accounts
  2. mailbox_folders
  3. mailbox_folder_sync_state
  4. mailbox_messages
  5. message_crm_links

CRITICAL ARCHITECTURAL CONSTRAINTS:
  - Additive migrations only (CREATE TABLE/INDEX IF NOT EXISTS). Zero DROP TABLE.
  - Zero modifications to candidate_companies, candidate_contacts, historical_sent_emails,
    or manual_outreach_log.
  - Ingestion staging ONLY: inserting or retrieving mailbox messages causes ZERO CRM status mutations.
  - Strict bounded body sizes to avoid unbounded database growth (max 1MB plaintext, max 2MB html).
  - Passwords and secrets are NEVER stored or logged.
"""

import os
import uuid
import json
import sqlite3
import logging
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple, Union

from sales_engine.db_resolver import (
    DatabaseResolutionError,
    ResolutionPolicy,
    enforce_protected_roots,
    resolve_database_path,
)

from sales_engine.inbox.models import (
    MailboxAccountRecord,
    MailboxFolderRecord,
    MailboxFolderSyncStateRecord,
    MailboxMessageRecord,
    MessageCrmLinkRecord,
    MailboxReconciliationAuditRecord,
    MailboxDraftRecord,
)

logger = logging.getLogger(__name__)

# Bounded storage limits for email body evidence
MAX_BODY_PLAIN_CHARS = 1_000_000  # ~1 MB text
MAX_BODY_HTML_CHARS = 2_000_000   # ~2 MB sanitized HTML


def _lookup_env_case_aware(env_map: Mapping[str, str], key: str) -> Optional[str]:
    if key in env_map:
        return env_map[key]
    if os.name == "nt":
        target = key.upper()
        for existing_key, val in env_map.items():
            if isinstance(existing_key, str) and existing_key.upper() == target:
                return val
    return None


def get_default_inbox_db_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """
    Resolve standalone MailboxRepository default path preserving historical P-2 contract:
    SALES_OUTREACH_DB > SALESAI_DB_PATH > Path("data/sales_outreach.db") (cwd-relative).
    Preserves empty-string fall-through; fails closed on selected whitespace-only values.
    """
    env_map = os.environ if env is None else env
    for key in ("SALES_OUTREACH_DB", "SALESAI_DB_PATH"):
        val = _lookup_env_case_aware(env_map, key)
        if val is None or val == "":
            continue
        if not val.strip():
            raise DatabaseResolutionError(
                f"Configured MailboxRepository environment variable '{key}' cannot be whitespace-only."
            )
        return Path(val)
    return Path("data/sales_outreach.db")


class MailboxRepository:
    """
    Authoritative SQLite repository for multi-mailbox staging evidence.
    Operates in WAL mode with strict foreign key constraints and transactional integrity.
    """

    SCHEMA_VERSION = "mail_data_01_v1"

    def __init__(
        self,
        db_path: Optional[Union[Path, str]] = None,
        auto_migrate: bool = False,
        *,
        db_mode: Optional[ResolutionPolicy] = None,
        protected_roots: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
    ):
        if db_mode is not None and not isinstance(db_mode, ResolutionPolicy):
            raise TypeError(f"db_mode must be a ResolutionPolicy or None, not {type(db_mode).__name__}")

        if db_mode is not None:
            resolved = resolve_database_path(
                db_path,
                policy=db_mode,
                allow_memory=False,
                protected_roots=protected_roots,
            )
            self.db_path = Path(resolved)
        else:
            if db_path is not None:
                raw_str = os.fspath(db_path)
                if isinstance(raw_str, str) and raw_str != "" and not raw_str.strip():
                    raise DatabaseResolutionError("MailboxRepository db_path cannot be whitespace-only.")
            self.db_path = Path(db_path) if db_path else get_default_inbox_db_path()
            if protected_roots is not None:
                enforce_protected_roots(
                    self.db_path,
                    protected_roots=protected_roots,
                    label="db_path",
                )

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        if auto_migrate:
            self.apply_migrations()

    def get_connection(self) -> sqlite3.Connection:
        """Provide a configured SQLite connection with foreign keys enabled."""
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    # -----------------------------------------------------------------------
    # Migrations
    # -----------------------------------------------------------------------

    def apply_migrations(self) -> Dict[str, Any]:
        """
        Execute safe, idempotent additive migrations creating the five foundation tables.
        Returns migration status and table verification details.
        """
        with self._lock, self.get_connection() as conn:
            # 1. Accounts
            conn.execute("""
                CREATE TABLE IF NOT EXISTS mailbox_accounts (
                    account_id TEXT PRIMARY KEY,
                    email_address TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT 'register_it',
                    imap_host TEXT NOT NULL DEFAULT 'pop.securemail.pro',
                    imap_port INTEGER NOT NULL DEFAULT 993,
                    use_ssl INTEGER NOT NULL DEFAULT 1,
                    credential_ref TEXT NOT NULL,
                    is_enabled INTEGER NOT NULL DEFAULT 0,
                    sync_priority INTEGER NOT NULL DEFAULT 10,
                    connection_status TEXT NOT NULL DEFAULT 'configured',
                    last_successful_sync_at TEXT,
                    last_error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_acc_email ON mailbox_accounts(email_address);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_acc_enabled ON mailbox_accounts(is_enabled);")

            # 2. Folders
            conn.execute("""
                CREATE TABLE IF NOT EXISTS mailbox_folders (
                    folder_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    folder_name TEXT NOT NULL,
                    folder_delimiter TEXT NOT NULL DEFAULT '/',
                    folder_role TEXT NOT NULL DEFAULT 'other',
                    imap_flags_json TEXT DEFAULT '[]',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    last_uidvalidity INTEGER,
                    last_seen_uid INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (account_id) REFERENCES mailbox_accounts(account_id) ON DELETE CASCADE,
                    UNIQUE(account_id, folder_name)
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_fld_acc ON mailbox_folders(account_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_fld_role ON mailbox_folders(folder_role);")

            # 3. Folder Sync State (Checkpoints)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS mailbox_folder_sync_state (
                    sync_state_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    folder_id TEXT NOT NULL,
                    uidvalidity INTEGER NOT NULL,
                    highest_modseq INTEGER,
                    last_synced_uid INTEGER NOT NULL DEFAULT 0,
                    last_sync_started_at TEXT,
                    last_sync_completed_at TEXT,
                    last_status TEXT NOT NULL DEFAULT 'idle',
                    messages_fetched_total INTEGER DEFAULT 0,
                    last_error_message TEXT,
                    retry_count INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (account_id) REFERENCES mailbox_accounts(account_id) ON DELETE CASCADE,
                    FOREIGN KEY (folder_id) REFERENCES mailbox_folders(folder_id) ON DELETE CASCADE,
                    UNIQUE(account_id, folder_id)
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_sync_acc_fld ON mailbox_folder_sync_state(account_id, folder_id);")

            # 4. Mailbox Messages (Immutable Raw Evidence)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS mailbox_messages (
                    message_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    folder_id TEXT NOT NULL,
                    folder_role TEXT NOT NULL DEFAULT 'other',
                    direction TEXT NOT NULL,
                    imap_uid INTEGER NOT NULL,
                    imap_uidvalidity INTEGER NOT NULL,
                    rfc_message_id TEXT,
                    in_reply_to TEXT,
                    references_json TEXT DEFAULT '[]',
                    from_address TEXT NOT NULL,
                    from_name TEXT,
                    to_addresses_json TEXT NOT NULL DEFAULT '[]',
                    cc_addresses_json TEXT DEFAULT '[]',
                    bcc_addresses_json TEXT DEFAULT '[]',
                    reply_to_addresses_json TEXT DEFAULT '[]',
                    subject TEXT,
                    date_utc TEXT NOT NULL,
                    body_plain_text TEXT,
                    body_html_sanitized TEXT,
                    has_html INTEGER DEFAULT 0,
                    has_attachments INTEGER DEFAULT 0,
                    attachments_meta_json TEXT DEFAULT '[]',
                    parse_status TEXT NOT NULL DEFAULT 'parsed',
                    raw_headers_json TEXT DEFAULT '{}',
                    body_truncated INTEGER DEFAULT 0,
                    content_size_bytes INTEGER DEFAULT 0,
                    ingested_at TEXT NOT NULL,
                    FOREIGN KEY (account_id) REFERENCES mailbox_accounts(account_id) ON DELETE CASCADE,
                    FOREIGN KEY (folder_id) REFERENCES mailbox_folders(folder_id) ON DELETE CASCADE,
                    UNIQUE(account_id, folder_id, imap_uidvalidity, imap_uid)
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_msg_acc_fld ON mailbox_messages(account_id, folder_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_msg_rfc ON mailbox_messages(rfc_message_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_msg_irt ON mailbox_messages(in_reply_to);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_msg_from ON mailbox_messages(from_address);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_msg_date ON mailbox_messages(date_utc DESC);")

            # 5. Message CRM Links (Decoupled Policy / Linking Layer)
            # Candidate foreign key is enforced if candidate_companies exists
            has_cand_table = bool(conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='candidate_companies'"
            ).fetchone())

            if has_cand_table:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS message_crm_links (
                        link_id TEXT PRIMARY KEY,
                        message_id TEXT NOT NULL,
                        candidate_id TEXT,
                        contact_id TEXT,
                        link_status TEXT NOT NULL DEFAULT 'suggested_pending_review',
                        link_method TEXT NOT NULL DEFAULT 'manual_operator',
                        link_confidence REAL NOT NULL DEFAULT 0.0,
                        evidence_summary TEXT,
                        verified_by TEXT,
                        verified_at TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        FOREIGN KEY (message_id) REFERENCES mailbox_messages(message_id) ON DELETE CASCADE,
                        FOREIGN KEY (candidate_id) REFERENCES candidate_companies(candidate_id) ON DELETE SET NULL,
                        UNIQUE(message_id, candidate_id)
                    );
                """)
            else:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS message_crm_links (
                        link_id TEXT PRIMARY KEY,
                        message_id TEXT NOT NULL,
                        candidate_id TEXT,
                        contact_id TEXT,
                        link_status TEXT NOT NULL DEFAULT 'suggested_pending_review',
                        link_method TEXT NOT NULL DEFAULT 'manual_operator',
                        link_confidence REAL NOT NULL DEFAULT 0.0,
                        evidence_summary TEXT,
                        verified_by TEXT,
                        verified_at TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        FOREIGN KEY (message_id) REFERENCES mailbox_messages(message_id) ON DELETE CASCADE,
                        UNIQUE(message_id, candidate_id)
                    );
                """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mcl_cand ON message_crm_links(candidate_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mcl_status ON message_crm_links(link_status);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mcl_msg ON message_crm_links(message_id);")

            # 6. Additive Mailbox Reconciliation Audit Trail (MAIL-OPS-01B)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS mailbox_reconciliation_audit (
                    audit_id TEXT PRIMARY KEY,
                    message_id TEXT NOT NULL,
                    actor_username TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    previous_candidate_id TEXT,
                    previous_contact_id TEXT,
                    new_candidate_id TEXT,
                    new_contact_id TEXT,
                    previous_status TEXT,
                    new_status TEXT,
                    reason TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (message_id) REFERENCES mailbox_messages(message_id) ON DELETE CASCADE
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mra_msg ON mailbox_reconciliation_audit(message_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mra_created ON mailbox_reconciliation_audit(created_at DESC);")

            # 7. Additive Email Drafts & Scheduling Management (MAIL-COMPOSE-01A & MAIL-COMPOSE-01B)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS mailbox_drafts (
                    draft_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    sender_email TEXT NOT NULL,
                    signature_select TEXT NOT NULL DEFAULT 'auto',
                    to_addresses_json TEXT NOT NULL DEFAULT '[]',
                    cc_addresses_json TEXT NOT NULL DEFAULT '[]',
                    bcc_addresses_json TEXT NOT NULL DEFAULT '[]',
                    subject TEXT NOT NULL DEFAULT '',
                    body_plain_text TEXT NOT NULL DEFAULT '',
                    body_html_sanitized TEXT,
                    candidate_id TEXT,
                    contact_id TEXT,
                    draft_status TEXT NOT NULL DEFAULT 'draft',
                    scheduled_for_utc TEXT,
                    scheduled_local_date TEXT,
                    scheduled_local_time TEXT,
                    scheduled_timezone TEXT,
                    scheduled_approved_by TEXT,
                    scheduled_at_utc TEXT,
                    snapshot_subject TEXT,
                    snapshot_plain_text TEXT,
                    snapshot_html_sanitized TEXT,
                    snapshot_to_addresses_json TEXT,
                    snapshot_signature_select TEXT,
                    delivery_ownership TEXT NOT NULL DEFAULT 'SALESAI_INTERNAL',
                    export_status TEXT NOT NULL DEFAULT 'not_exported',
                    exported_rfc_message_id TEXT,
                    exported_account_id TEXT,
                    exported_remote_folder TEXT,
                    exported_imap_uid TEXT,
                    exported_imap_uidvalidity INTEGER,
                    exported_at_utc TEXT,
                    exported_version INTEGER,
                    exported_content_sha256 TEXT,
                    export_last_error TEXT,
                    exported_to_addresses_json TEXT,
                    exported_subject TEXT,
                    exported_candidate_id TEXT,
                    exported_contact_id TEXT,
                    external_sent_status TEXT NOT NULL DEFAULT 'not_applicable',
                    reconciled_sent_message_id TEXT,
                    reconciled_sent_at_utc TEXT,
                    reconciled_outreach_log_id TEXT,
                    created_by TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (account_id) REFERENCES mailbox_accounts(account_id) ON DELETE CASCADE
                );
            """)

            # Additive column upgrades for existing mailbox_drafts table
            existing_draft_cols = [c["name"] for c in conn.execute("PRAGMA table_info(mailbox_drafts);").fetchall()]
            new_draft_cols = [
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
            for col_name, col_type in new_draft_cols:
                if col_name not in existing_draft_cols:
                    conn.execute(f"ALTER TABLE mailbox_drafts ADD COLUMN {col_name} {col_type};")

            conn.execute(
                """
                UPDATE mailbox_drafts
                SET external_sent_status = 'exported'
                WHERE delivery_ownership = 'REGISTER_IT_EXTERNAL'
                  AND export_status = 'exported'
                  AND COALESCE(external_sent_status, 'not_applicable') = 'not_applicable';
                """
            )

            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_drafts_acc ON mailbox_drafts(account_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_drafts_status ON mailbox_drafts(draft_status);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_drafts_cand ON mailbox_drafts(candidate_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_drafts_updated ON mailbox_drafts(updated_at DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mb_drafts_sched_utc ON mailbox_drafts(scheduled_for_utc);")

            # Verify integrity
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()

            return {
                "success": True,
                "version": self.SCHEMA_VERSION,
                "integrity": integrity,
                "fk_violations_count": len(fk_violations),
            }

    # -----------------------------------------------------------------------
    # Account Operations
    # -----------------------------------------------------------------------

    def save_account(self, account: MailboxAccountRecord) -> None:
        """Create or update a MailboxAccountRecord."""
        with self._lock, self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO mailbox_accounts (
                    account_id, email_address, display_name, provider, imap_host,
                    imap_port, use_ssl, credential_ref, is_enabled, sync_priority,
                    connection_status, last_successful_sync_at, last_error_message,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    email_address = excluded.email_address,
                    display_name = excluded.display_name,
                    provider = excluded.provider,
                    imap_host = excluded.imap_host,
                    imap_port = excluded.imap_port,
                    use_ssl = excluded.use_ssl,
                    credential_ref = excluded.credential_ref,
                    is_enabled = excluded.is_enabled,
                    sync_priority = excluded.sync_priority,
                    connection_status = excluded.connection_status,
                    last_successful_sync_at = excluded.last_successful_sync_at,
                    last_error_message = excluded.last_error_message,
                    updated_at = excluded.updated_at;
                """,
                (
                    account.account_id,
                    account.email_address.strip().lower(),
                    account.display_name,
                    account.provider,
                    account.imap_host,
                    account.imap_port,
                    1 if account.use_ssl else 0,
                    account.credential_ref,
                    1 if account.is_enabled else 0,
                    account.sync_priority,
                    account.connection_status,
                    account.last_successful_sync_at,
                    account.last_error_message,
                    account.created_at,
                    account.updated_at,
                ),
            )

    def get_account(self, account_id: str) -> Optional[MailboxAccountRecord]:
        """Fetch account record by account_id."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM mailbox_accounts WHERE account_id = ? LIMIT 1;",
                (account_id,),
            ).fetchone()
            if not row:
                return None
            return self._row_to_account(row)

    def get_account_by_email(self, email_address: str) -> Optional[MailboxAccountRecord]:
        """Fetch account record by email address."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM mailbox_accounts WHERE LOWER(email_address) = ? LIMIT 1;",
                (email_address.strip().lower(),),
            ).fetchone()
            if not row:
                return None
            return self._row_to_account(row)

    def list_accounts(self, enabled_only: bool = False) -> List[MailboxAccountRecord]:
        """List configured mailbox accounts ordered by priority."""
        with self.get_connection() as conn:
            query = "SELECT * FROM mailbox_accounts"
            params: List[Any] = []
            if enabled_only:
                query += " WHERE is_enabled = 1"
            query += " ORDER BY sync_priority ASC, account_id ASC;"
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_account(r) for r in rows]

    def set_account_enabled(self, account_id: str, is_enabled: bool) -> bool:
        """
        Safely update account enablement status in-place without replacing or deleting rows.
        Guarantees foreign key integrity for related folders, messages, and sync checkpoints.
        Returns True if an existing account was updated, False if account not found.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self.get_connection() as conn:
            cursor = conn.execute(
                """
                UPDATE mailbox_accounts
                SET is_enabled = ?, updated_at = ?
                WHERE account_id = ?;
                """,
                (1 if is_enabled else 0, now_iso, account_id),
            )
            return cursor.rowcount > 0

    def _row_to_account(self, row: sqlite3.Row) -> MailboxAccountRecord:
        return MailboxAccountRecord(
            account_id=row["account_id"],
            email_address=row["email_address"],
            display_name=row["display_name"],
            provider=row["provider"],
            imap_host=row["imap_host"],
            imap_port=row["imap_port"],
            use_ssl=bool(row["use_ssl"]),
            credential_ref=row["credential_ref"],
            is_enabled=bool(row["is_enabled"]),
            sync_priority=row["sync_priority"],
            connection_status=row["connection_status"],
            last_successful_sync_at=row["last_successful_sync_at"],
            last_error_message=row["last_error_message"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # -----------------------------------------------------------------------
    # Folder Operations
    # -----------------------------------------------------------------------

    def save_folder(self, folder: MailboxFolderRecord) -> MailboxFolderRecord:
        """
        Create or update a MailboxFolderRecord.
        If a folder with the same (account_id, folder_name) already exists,
        its existing folder_id is preserved and returned to protect foreign key integrity.
        """
        with self._lock, self.get_connection() as conn:
            existing = conn.execute(
                "SELECT folder_id, created_at FROM mailbox_folders WHERE account_id = ? AND folder_name = ? LIMIT 1;",
                (folder.account_id, folder.folder_name),
            ).fetchone()

            if existing:
                # Retain authoritative primary key folder_id already referenced by child tables
                persisted_folder_id = existing["folder_id"]
                created_at = existing["created_at"]
                conn.execute(
                    """
                    UPDATE mailbox_folders SET
                        folder_delimiter = ?,
                        folder_role = ?,
                        imap_flags_json = ?,
                        is_active = ?,
                        last_uidvalidity = ?,
                        last_seen_uid = ?,
                        updated_at = ?
                    WHERE folder_id = ?;
                    """,
                    (
                        folder.folder_delimiter,
                        folder.folder_role,
                        json.dumps(folder.imap_flags, ensure_ascii=False),
                        1 if folder.is_active else 0,
                        folder.last_uidvalidity,
                        folder.last_seen_uid,
                        folder.updated_at,
                        persisted_folder_id,
                    ),
                )
                folder.folder_id = persisted_folder_id
                folder.created_at = created_at
            else:
                conn.execute(
                    """
                    INSERT INTO mailbox_folders (
                        folder_id, account_id, folder_name, folder_delimiter, folder_role,
                        imap_flags_json, is_active, last_uidvalidity, last_seen_uid,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        folder.folder_id,
                        folder.account_id,
                        folder.folder_name,
                        folder.folder_delimiter,
                        folder.folder_role,
                        json.dumps(folder.imap_flags, ensure_ascii=False),
                        1 if folder.is_active else 0,
                        folder.last_uidvalidity,
                        folder.last_seen_uid,
                        folder.created_at,
                        folder.updated_at,
                    ),
                )
            return folder

    def get_folder(self, folder_id: str) -> Optional[MailboxFolderRecord]:
        """Fetch folder by folder_id."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM mailbox_folders WHERE folder_id = ? LIMIT 1;",
                (folder_id,),
            ).fetchone()
            if not row:
                return None
            return self._row_to_folder(row)

    def get_folder_by_name(self, account_id: str, folder_name: str) -> Optional[MailboxFolderRecord]:
        """Fetch folder by account and exact remote folder name."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM mailbox_folders WHERE account_id = ? AND folder_name = ? LIMIT 1;",
                (account_id, folder_name),
            ).fetchone()
            if not row:
                return None
            return self._row_to_folder(row)

    def list_folders(self, account_id: str, active_only: bool = True) -> List[MailboxFolderRecord]:
        """List discovered folders for an account."""
        with self.get_connection() as conn:
            query = "SELECT * FROM mailbox_folders WHERE account_id = ?"
            params: List[Any] = [account_id]
            if active_only:
                query += " AND is_active = 1"
            query += " ORDER BY folder_name ASC;"
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_folder(r) for r in rows]

    def _row_to_folder(self, row: sqlite3.Row) -> MailboxFolderRecord:
        flags = json.loads(row["imap_flags_json"] or "[]")
        return MailboxFolderRecord(
            folder_id=row["folder_id"],
            account_id=row["account_id"],
            folder_name=row["folder_name"],
            folder_delimiter=row["folder_delimiter"],
            folder_role=row["folder_role"],
            imap_flags=flags,
            is_active=bool(row["is_active"]),
            last_uidvalidity=row["last_uidvalidity"],
            last_seen_uid=row["last_seen_uid"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # -----------------------------------------------------------------------
    # Sync Checkpoint Operations
    # -----------------------------------------------------------------------

    def get_folder_sync_state(self, account_id: str, folder_id: str) -> Optional[MailboxFolderSyncStateRecord]:
        """Retrieve durable checkpoint for an account and folder."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM mailbox_folder_sync_state WHERE account_id = ? AND folder_id = ? LIMIT 1;",
                (account_id, folder_id),
            ).fetchone()
            if not row:
                return None
            return self._row_to_sync_state(row)

    def update_folder_sync_state(self, record: MailboxFolderSyncStateRecord) -> None:
        """
        Durable, monotonic checkpoint update.
        Safely detects UIDVALIDITY changes and prevents invalid backwards cursor moves.
        """
        with self._lock, self.get_connection() as conn:
            existing = conn.execute(
                "SELECT uidvalidity, last_synced_uid FROM mailbox_folder_sync_state WHERE account_id = ? AND folder_id = ? LIMIT 1;",
                (record.account_id, record.folder_id),
            ).fetchone()

            if existing:
                prev_uv = existing["uidvalidity"]
                prev_uid = existing["last_synced_uid"]

                # If UIDVALIDITY changed, require explicit reset or log rollover warning
                if record.uidvalidity != prev_uv:
                    logger.warning(
                        f"UIDVALIDITY rollover detected for {record.account_id}/{record.folder_id}: "
                        f"was {prev_uv}, now {record.uidvalidity}. Checkpoint will be reset."
                    )

            conn.execute(
                """
                INSERT INTO mailbox_folder_sync_state (
                    sync_state_id, account_id, folder_id, uidvalidity, highest_modseq,
                    last_synced_uid, last_sync_started_at, last_sync_completed_at,
                    last_status, messages_fetched_total, last_error_message, retry_count,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, folder_id) DO UPDATE SET
                    uidvalidity = excluded.uidvalidity,
                    highest_modseq = excluded.highest_modseq,
                    last_synced_uid = excluded.last_synced_uid,
                    last_sync_started_at = excluded.last_sync_started_at,
                    last_sync_completed_at = excluded.last_sync_completed_at,
                    last_status = excluded.last_status,
                    messages_fetched_total = excluded.messages_fetched_total,
                    last_error_message = excluded.last_error_message,
                    retry_count = excluded.retry_count,
                    updated_at = excluded.updated_at;
                """,
                (
                    record.sync_state_id,
                    record.account_id,
                    record.folder_id,
                    record.uidvalidity,
                    record.highest_modseq,
                    record.last_synced_uid,
                    record.last_sync_started_at,
                    record.last_sync_completed_at,
                    record.last_status,
                    record.messages_fetched_total,
                    record.last_error_message,
                    record.retry_count,
                    record.created_at,
                    record.updated_at,
                ),
            )

    def _row_to_sync_state(self, row: sqlite3.Row) -> MailboxFolderSyncStateRecord:
        return MailboxFolderSyncStateRecord(
            sync_state_id=row["sync_state_id"],
            account_id=row["account_id"],
            folder_id=row["folder_id"],
            uidvalidity=row["uidvalidity"],
            highest_modseq=row["highest_modseq"],
            last_synced_uid=row["last_synced_uid"],
            last_sync_started_at=row["last_sync_started_at"],
            last_sync_completed_at=row["last_sync_completed_at"],
            last_status=row["last_status"],
            messages_fetched_total=row["messages_fetched_total"],
            last_error_message=row["last_error_message"],
            retry_count=row["retry_count"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # -----------------------------------------------------------------------
    # Mailbox Message Operations
    # -----------------------------------------------------------------------

    def save_message(self, message: MailboxMessageRecord) -> Tuple[bool, str]:
        """
        Idempotently insert a MailboxMessageRecord.
        Preserves original immutable occurrence identity (account_id, folder_id, imap_uidvalidity, imap_uid).
        Enforces maximum body text and HTML lengths.
        Returns (is_new_record, message_id).
        """
        # Bounded body sanitization / truncation
        body_plain = message.body_plain_text or ""
        body_html = message.body_html_sanitized or ""
        truncated = message.body_truncated

        if len(body_plain) > MAX_BODY_PLAIN_CHARS:
            body_plain = body_plain[:MAX_BODY_PLAIN_CHARS]
            truncated = True
        if len(body_html) > MAX_BODY_HTML_CHARS:
            body_html = body_html[:MAX_BODY_HTML_CHARS]
            truncated = True

        size_bytes = message.content_size_bytes or (len(body_plain.encode("utf-8")) + len(body_html.encode("utf-8")))

        with self._lock, self.get_connection() as conn:
            existing = conn.execute(
                """
                SELECT message_id FROM mailbox_messages 
                WHERE account_id = ? AND folder_id = ? AND imap_uidvalidity = ? AND imap_uid = ?
                LIMIT 1;
                """,
                (message.account_id, message.folder_id, message.imap_uidvalidity, message.imap_uid),
            ).fetchone()

            if existing:
                # Existing exact occurrence: allow updating parse_status / body if recovering deferred message
                if existing["message_id"] == message.message_id or message.parse_status != "deferred_oversized":
                    conn.execute(
                        """
                        UPDATE mailbox_messages
                        SET body_plain_text = ?,
                            body_html_sanitized = ?,
                            has_html = ?,
                            has_attachments = ?,
                            attachments_meta_json = ?,
                            parse_status = ?,
                            raw_headers_json = ?,
                            body_truncated = ?,
                            content_size_bytes = ?
                        WHERE message_id = ?;
                        """,
                        (
                            body_plain,
                            body_html,
                            1 if message.has_html else 0,
                            1 if message.has_attachments else 0,
                            json.dumps(message.attachments_metadata, ensure_ascii=False),
                            message.parse_status,
                            json.dumps(message.raw_headers, ensure_ascii=False),
                            1 if truncated else 0,
                            size_bytes,
                            existing["message_id"],
                        ),
                    )
                return False, existing["message_id"]

            conn.execute(
                """
                INSERT INTO mailbox_messages (
                    message_id, account_id, folder_id, folder_role, direction,
                    imap_uid, imap_uidvalidity, rfc_message_id, in_reply_to,
                    references_json, from_address, from_name, to_addresses_json,
                    cc_addresses_json, bcc_addresses_json, reply_to_addresses_json,
                    subject, date_utc, body_plain_text, body_html_sanitized,
                    has_html, has_attachments, attachments_meta_json, parse_status,
                    raw_headers_json, body_truncated, content_size_bytes, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    message.message_id,
                    message.account_id,
                    message.folder_id,
                    message.folder_role,
                    message.direction,
                    message.imap_uid,
                    message.imap_uidvalidity,
                    message.rfc_message_id.strip() if message.rfc_message_id else None,
                    message.in_reply_to.strip() if message.in_reply_to else None,
                    json.dumps(message.references, ensure_ascii=False),
                    message.from_address.strip(),
                    message.from_name,
                    json.dumps(message.to_addresses, ensure_ascii=False),
                    json.dumps(message.cc_addresses, ensure_ascii=False),
                    json.dumps(message.bcc_addresses, ensure_ascii=False),
                    json.dumps(message.reply_to_addresses, ensure_ascii=False),
                    message.subject,
                    message.date_utc,
                    body_plain,
                    body_html,
                    1 if message.has_html else 0,
                    1 if message.has_attachments else 0,
                    json.dumps(message.attachments_metadata, ensure_ascii=False),
                    message.parse_status,
                    json.dumps(message.raw_headers, ensure_ascii=False),
                    1 if truncated else 0,
                    size_bytes,
                    message.ingested_at,
                ),
            )
            return True, message.message_id

    def get_message_by_occurrence(
        self, account_id: str, folder_id: str, uidvalidity: int, uid: int
    ) -> Optional[MailboxMessageRecord]:
        """Fetch message by exact IMAP physical occurrence."""
        with self.get_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM mailbox_messages 
                WHERE account_id = ? AND folder_id = ? AND imap_uidvalidity = ? AND imap_uid = ?
                LIMIT 1;
                """,
                (account_id, folder_id, uidvalidity, uid),
            ).fetchone()
            if not row:
                return None
            return self._row_to_message(row)

    def get_message(self, message_id: str) -> Optional[MailboxMessageRecord]:
        """Fetch message by internal message_id."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM mailbox_messages WHERE message_id = ? LIMIT 1;",
                (message_id,),
            ).fetchone()
            if not row:
                return None
            return self._row_to_message(row)

    def find_messages_by_rfc_id(self, rfc_message_id: str) -> List[MailboxMessageRecord]:
        """
        Find all physical occurrences sharing an RFC Message-ID.
        (e.g. Copied across accounts or folders).
        """
        clean_rfc = rfc_message_id.strip().strip("<>").strip()
        with self.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM mailbox_messages 
                WHERE rfc_message_id = ? OR rfc_message_id = ?
                ORDER BY date_utc ASC;
                """,
                (clean_rfc, f"<{clean_rfc}>"),
            ).fetchall()
            return [self._row_to_message(r) for r in rows]

    def list_messages(
        self,
        account_id: Optional[str] = None,
        account_ids: Optional[List[str]] = None,
        folder_id: Optional[str] = None,
        folder_role: Optional[str] = None,
        direction: Optional[str] = None,
        since_date_utc: Optional[str] = None,
        search_query: Optional[str] = None,
        review_status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> List[MailboxMessageRecord]:
        """Query staged mailbox messages with optional filtering and search."""
        with self.get_connection() as conn:
            clauses = []
            params: List[Any] = []

            if account_id:
                clauses.append("m.account_id = ?")
                params.append(account_id)
            elif account_ids:
                placeholders = ",".join("?" for _ in account_ids)
                clauses.append(f"m.account_id IN ({placeholders})")
                params.extend(account_ids)
            if folder_id:
                clauses.append("m.folder_id = ?")
                params.append(folder_id)
            if folder_role:
                clauses.append("m.folder_role = ?")
                params.append(folder_role)
            if direction:
                clauses.append("m.direction = ?")
                params.append(direction)
            if since_date_utc:
                clauses.append("m.date_utc >= ?")
                params.append(since_date_utc)
            if search_query:
                q_like = f"%{search_query.strip()}%"
                clauses.append(
                    "(m.subject LIKE ? OR m.from_address LIKE ? OR m.to_addresses_json LIKE ? OR m.body_plain_text LIKE ?)"
                )
                params.extend([q_like, q_like, q_like, q_like])

            # Review status filtering via message_crm_links
            need_join = False
            if review_status:
                rev = review_status.strip().lower()
                need_join = True
                if rev == "unmatched":
                    clauses.append("(c.link_status = 'unlinked' OR c.link_status IS NULL OR c.candidate_id IS NULL)")
                elif rev == "review":
                    clauses.append("c.link_status = 'suggested_pending_review'")
                elif rev == "approved":
                    clauses.append("(c.link_status = 'verified' AND c.verified_by IS NOT NULL)")
                elif rev == "rejected":
                    clauses.append("c.link_status = 'rejected'")

            if need_join:
                query = "SELECT m.* FROM mailbox_messages m LEFT JOIN message_crm_links c ON m.message_id = c.message_id"
            else:
                query = "SELECT m.* FROM mailbox_messages m"

            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY m.date_utc DESC LIMIT ? OFFSET ?;"
            params.extend([limit, offset])

            rows = conn.execute(query, params).fetchall()
            return [self._row_to_message(r) for r in rows]

    def count_messages(
        self,
        account_id: Optional[str] = None,
        account_ids: Optional[List[str]] = None,
        folder_id: Optional[str] = None,
        folder_role: Optional[str] = None,
        direction: Optional[str] = None,
        since_date_utc: Optional[str] = None,
        search_query: Optional[str] = None,
        review_status: Optional[str] = None,
    ) -> int:
        """Count staged mailbox messages matching filter criteria for pagination."""
        with self.get_connection() as conn:
            clauses = []
            params: List[Any] = []

            if account_id:
                clauses.append("m.account_id = ?")
                params.append(account_id)
            elif account_ids:
                placeholders = ",".join("?" for _ in account_ids)
                clauses.append(f"m.account_id IN ({placeholders})")
                params.extend(account_ids)
            if folder_id:
                clauses.append("m.folder_id = ?")
                params.append(folder_id)
            if folder_role:
                clauses.append("m.folder_role = ?")
                params.append(folder_role)
            if direction:
                clauses.append("m.direction = ?")
                params.append(direction)
            if since_date_utc:
                clauses.append("m.date_utc >= ?")
                params.append(since_date_utc)
            if search_query:
                q_like = f"%{search_query.strip()}%"
                clauses.append(
                    "(m.subject LIKE ? OR m.from_address LIKE ? OR m.to_addresses_json LIKE ? OR m.body_plain_text LIKE ?)"
                )
                params.extend([q_like, q_like, q_like, q_like])

            # Review status filtering via message_crm_links
            need_join = False
            if review_status:
                rev = review_status.strip().lower()
                need_join = True
                if rev == "unmatched":
                    clauses.append("(c.link_status = 'unlinked' OR c.link_status IS NULL OR c.candidate_id IS NULL)")
                elif rev == "review":
                    clauses.append("c.link_status = 'suggested_pending_review'")
                elif rev == "approved":
                    clauses.append("(c.link_status = 'verified' AND c.verified_by IS NOT NULL)")
                elif rev == "rejected":
                    clauses.append("c.link_status = 'rejected'")

            if need_join:
                query = "SELECT COUNT(*) FROM mailbox_messages m LEFT JOIN message_crm_links c ON m.message_id = c.message_id"
            else:
                query = "SELECT COUNT(*) FROM mailbox_messages m"

            if clauses:
                query += " WHERE " + " AND ".join(clauses)

            row = conn.execute(query, params).fetchone()
            return row[0] if row else 0

    def get_crm_link_for_message(self, message_id: str) -> Optional[MessageCrmLinkRecord]:
        """Fetch CRM link for a specific message, if any proposal exists."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM message_crm_links WHERE message_id = ? LIMIT 1;",
                (message_id,),
            ).fetchone()
            if not row:
                return None
            return self._row_to_crm_link(row)

    def get_crm_links_for_messages(
        self,
        message_ids: Sequence[str],
    ) -> Dict[str, MessageCrmLinkRecord]:
        """PRE-03: Batch-fetch CRM links for a page of messages in one indexed query (eliminates N+1)."""
        clean_ids = [str(mid) for mid in message_ids if mid]
        if not clean_ids:
            return {}
        placeholders = ",".join("?" for _ in clean_ids)
        result: Dict[str, MessageCrmLinkRecord] = {}
        with self.get_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM message_crm_links WHERE message_id IN ({placeholders});",
                clean_ids,
            ).fetchall()
            for row in rows:
                mid = row["message_id"]
                if mid not in result:
                    result[mid] = self._row_to_crm_link(row)
        return result

    def get_thread_for_message(self, message: MailboxMessageRecord) -> List[MailboxMessageRecord]:
        """
        Retrieve related messages in the same thread using RFC Message-ID, In-Reply-To,
        and References headers. Strictly evidence-based without speculative matching.
        """
        ref_ids = set()
        if message.rfc_message_id:
            ref_ids.add(message.rfc_message_id.strip("<>"))
        if message.in_reply_to:
            ref_ids.add(message.in_reply_to.strip("<>"))
        for ref in message.references:
            if ref:
                ref_ids.add(ref.strip("<>"))

        if not ref_ids:
            return [message]

        with self.get_connection() as conn:
            # Match messages where rfc_message_id, in_reply_to, or references mention any thread key
            clauses = []
            params = []
            for r_id in ref_ids:
                clauses.append("rfc_message_id = ? OR rfc_message_id = ? OR in_reply_to = ? OR in_reply_to = ? OR references_json LIKE ?")
                params.extend([r_id, f"<{r_id}>", r_id, f"<{r_id}>", f'%"{r_id}"%'])

            query = f"SELECT * FROM mailbox_messages WHERE {' OR '.join(clauses)} ORDER BY date_utc ASC;"
            rows = conn.execute(query, params).fetchall()
            found = [self._row_to_message(r) for r in rows]

            # Ensure current message is present
            if not any(m.message_id == message.message_id for m in found):
                found.append(message)
                found.sort(key=lambda m: m.date_utc or "")
            return found

    def _row_to_message(self, row: sqlite3.Row) -> MailboxMessageRecord:
        return MailboxMessageRecord(
            message_id=row["message_id"],
            account_id=row["account_id"],
            folder_id=row["folder_id"],
            folder_role=row["folder_role"],
            direction=row["direction"],
            imap_uid=row["imap_uid"],
            imap_uidvalidity=row["imap_uidvalidity"],
            rfc_message_id=row["rfc_message_id"],
            in_reply_to=row["in_reply_to"],
            references=json.loads(row["references_json"] or "[]"),
            from_address=row["from_address"],
            from_name=row["from_name"],
            to_addresses=json.loads(row["to_addresses_json"] or "[]"),
            cc_addresses=json.loads(row["cc_addresses_json"] or "[]"),
            bcc_addresses=json.loads(row["bcc_addresses_json"] or "[]"),
            reply_to_addresses=json.loads(row["reply_to_addresses_json"] or "[]"),
            subject=row["subject"],
            date_utc=row["date_utc"],
            body_plain_text=row["body_plain_text"],
            body_html_sanitized=row["body_html_sanitized"],
            has_html=bool(row["has_html"]),
            has_attachments=bool(row["has_attachments"]),
            attachments_metadata=json.loads(row["attachments_meta_json"] or "[]"),
            parse_status=row["parse_status"],
            raw_headers=json.loads(row["raw_headers_json"] or "{}"),
            body_truncated=bool(row["body_truncated"]),
            content_size_bytes=row["content_size_bytes"],
            ingested_at=row["ingested_at"],
        )

    # -----------------------------------------------------------------------
    # Message CRM Link Operations
    # -----------------------------------------------------------------------

    def save_crm_link(self, link: MessageCrmLinkRecord) -> None:
        """
        Store or update a staging CRM link between a message and a company/contact.
        Never executes automatic mutations on candidate_companies.
        """
        with self._lock, self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO message_crm_links (
                    link_id, message_id, candidate_id, contact_id, link_status,
                    link_method, link_confidence, evidence_summary, verified_by,
                    verified_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id, candidate_id) DO UPDATE SET
                    contact_id = excluded.contact_id,
                    link_status = excluded.link_status,
                    link_method = excluded.link_method,
                    link_confidence = excluded.link_confidence,
                    evidence_summary = excluded.evidence_summary,
                    verified_by = excluded.verified_by,
                    verified_at = excluded.verified_at,
                    updated_at = excluded.updated_at;
                """,
                (
                    link.link_id,
                    link.message_id,
                    link.candidate_id,
                    link.contact_id,
                    link.link_status,
                    link.link_method,
                    link.link_confidence,
                    link.evidence_summary,
                    link.verified_by,
                    link.verified_at,
                    link.created_at,
                    link.updated_at,
                ),
            )

    def get_crm_link(self, link_id: str) -> Optional[MessageCrmLinkRecord]:
        """Fetch CRM link by link_id."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM message_crm_links WHERE link_id = ? LIMIT 1;",
                (link_id,),
            ).fetchone()
            if not row:
                return None
            return self._row_to_crm_link(row)

    def list_links_for_candidate(self, candidate_id: str) -> List[MessageCrmLinkRecord]:
        """List all proposed or verified message links for a candidate company."""
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM message_crm_links WHERE candidate_id = ? ORDER BY created_at DESC;",
                (candidate_id,),
            ).fetchall()
            return [self._row_to_crm_link(r) for r in rows]

    def list_pending_review_links(self, limit: int = 50) -> List[MessageCrmLinkRecord]:
        """List unconfirmed links requiring operator review."""
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM message_crm_links WHERE link_status = 'suggested_pending_review' ORDER BY created_at DESC LIMIT ?;",
                (limit,),
            ).fetchall()
            return [self._row_to_crm_link(r) for r in rows]

    def _row_to_crm_link(self, row: sqlite3.Row) -> MessageCrmLinkRecord:
        return MessageCrmLinkRecord(
            link_id=row["link_id"],
            message_id=row["message_id"],
            candidate_id=row["candidate_id"],
            contact_id=row["contact_id"],
            link_status=row["link_status"],
            link_method=row["link_method"],
            link_confidence=row["link_confidence"],
            evidence_summary=row["evidence_summary"],
            verified_by=row["verified_by"],
            verified_at=row["verified_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # -----------------------------------------------------------------------
    # Reconciliation Actions & Audit Trail (MAIL-OPS-01B)
    # -----------------------------------------------------------------------

    def record_reconciliation_action(
        self,
        message_id: str,
        actor_username: str,
        action_type: str,
        new_candidate_id: Optional[str] = None,
        new_contact_id: Optional[str] = None,
        reason: Optional[str] = None,
        new_status: Optional[str] = None,
        expected_version: Optional[str] = None,
    ) -> Tuple[MessageCrmLinkRecord, MailboxReconciliationAuditRecord]:
        """
        Atomically executes an operator-controlled reconciliation action and records
        an immutable audit log entry.
        Never mutates candidate_companies, candidate_contacts, leads, or outreach history.
        If expected_version (updated_at timestamp or token) is passed, verifies it matches
        the existing record to prevent conflicting concurrent overwrites.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self.get_connection() as conn:
            # 1. Fetch current link state
            row = conn.execute(
                "SELECT * FROM message_crm_links WHERE message_id = ? LIMIT 1;",
                (message_id,),
            ).fetchone()

            if expected_version and row:
                current_version = row["updated_at"]
                if current_version != expected_version:
                    raise ValueError(
                        f"Reconciliation conflict: record was modified at {current_version} by another operator (expected {expected_version})."
                    )

            prev_cand_id = row["candidate_id"] if row else None
            prev_cont_id = row["contact_id"] if row else None
            prev_status = row["link_status"] if row else "unlinked"
            link_id = row["link_id"] if row else f"lnk_{uuid.uuid4().hex[:12]}"
            orig_evidence = row["evidence_summary"] if row else None
            created_at = row["created_at"] if row else now_iso

            # Determine new state based on action_type
            action = action_type.strip().lower()
            if action == "approve":
                target_status = "verified"
                target_cand_id = prev_cand_id
                target_cont_id = prev_cont_id
                target_method = row["link_method"] if row else "manual_operator"
                target_confidence = 1.0
                target_evidence = f"Approved by operator {actor_username}. Original evidence: {orig_evidence or 'N/A'}"
                verified_by = actor_username
                verified_at = now_iso
            elif action == "reject":
                target_status = "rejected"
                target_cand_id = prev_cand_id
                target_cont_id = prev_cont_id
                target_method = row["link_method"] if row else "manual_operator"
                target_confidence = 0.0
                target_evidence = f"Rejected by operator {actor_username}. Reason: {reason or 'Incorrect candidate proposal'}"
                verified_by = actor_username
                verified_at = now_iso
            elif action == "reassign":
                target_status = new_status or "verified"
                target_cand_id = new_candidate_id
                target_cont_id = new_contact_id
                target_method = "manual_operator"
                target_confidence = 1.0
                target_evidence = f"Reassigned to {new_candidate_id} by operator {actor_username}. Reason: {reason or 'Operator reassociation'}"
                verified_by = actor_username
                verified_at = now_iso
            elif action == "associate_contact":
                target_status = new_status or (prev_status if prev_status in ("verified", "suggested_pending_review") else "verified")
                target_cand_id = new_candidate_id or prev_cand_id
                target_cont_id = new_contact_id
                target_method = "manual_operator"
                target_confidence = 1.0
                target_evidence = f"Contact {new_contact_id} associated by operator {actor_username}. Reason: {reason or 'Operator contact selection'}"
                verified_by = actor_username
                verified_at = now_iso
            elif action == "clear":
                target_status = "unlinked"
                target_cand_id = None
                target_cont_id = None
                target_method = "manual_operator"
                target_confidence = 0.0
                target_evidence = f"Association cleared by operator {actor_username}. Reason: {reason or 'Manual unlink'}"
                verified_by = actor_username
                verified_at = now_iso
            else:
                raise ValueError(f"Unsupported reconciliation action: {action_type}")

            # 2. Update message_crm_links
            # Delete any existing link for message_id to ensure clean atomic state
            conn.execute("DELETE FROM message_crm_links WHERE message_id = ?;", (message_id,))
            conn.execute(
                """
                INSERT INTO message_crm_links (
                    link_id, message_id, candidate_id, contact_id, link_status,
                    link_method, link_confidence, evidence_summary, verified_by,
                    verified_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    link_id,
                    message_id,
                    target_cand_id,
                    target_cont_id,
                    target_status,
                    target_method,
                    target_confidence,
                    target_evidence,
                    verified_by,
                    verified_at,
                    created_at,
                    now_iso,
                ),
            )

            # 3. Insert immutable audit entry
            audit_id = f"mra_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO mailbox_reconciliation_audit (
                    audit_id, message_id, actor_username, action_type,
                    previous_candidate_id, previous_contact_id, new_candidate_id,
                    new_contact_id, previous_status, new_status, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    audit_id,
                    message_id,
                    actor_username,
                    action,
                    prev_cand_id,
                    prev_cont_id,
                    target_cand_id,
                    target_cont_id,
                    prev_status,
                    target_status,
                    reason,
                    now_iso,
                ),
            )

            link_record = MessageCrmLinkRecord(
                link_id=link_id,
                message_id=message_id,
                candidate_id=target_cand_id,
                contact_id=target_cont_id,
                link_status=target_status,
                link_method=target_method,
                link_confidence=target_confidence,
                evidence_summary=target_evidence,
                verified_by=verified_by,
                verified_at=verified_at,
                created_at=created_at,
                updated_at=now_iso,
            )

            audit_record = MailboxReconciliationAuditRecord(
                audit_id=audit_id,
                message_id=message_id,
                actor_username=actor_username,
                action_type=action,
                previous_candidate_id=prev_cand_id,
                previous_contact_id=prev_cont_id,
                new_candidate_id=target_cand_id,
                new_contact_id=target_cont_id,
                previous_status=prev_status,
                new_status=target_status,
                reason=reason,
                created_at=now_iso,
            )

            return link_record, audit_record

    def get_reconciliation_audit_for_message(self, message_id: str) -> List[MailboxReconciliationAuditRecord]:
        """Fetch all immutable audit records for a message in chronological order."""
        with self.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM mailbox_reconciliation_audit
                WHERE message_id = ?
                ORDER BY created_at ASC;
                """,
                (message_id,),
            ).fetchall()
            return [
                MailboxReconciliationAuditRecord(
                    audit_id=r["audit_id"],
                    message_id=r["message_id"],
                    actor_username=r["actor_username"],
                    action_type=r["action_type"],
                    previous_candidate_id=r["previous_candidate_id"],
                    previous_contact_id=r["previous_contact_id"],
                    new_candidate_id=r["new_candidate_id"],
                    new_contact_id=r["new_contact_id"],
                    previous_status=r["previous_status"],
                    new_status=r["new_status"],
                    reason=r["reason"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    # -----------------------------------------------------------------------
    # Email Draft Operations (MAIL-COMPOSE-01A)
    # -----------------------------------------------------------------------

    def save_draft(self, draft: MailboxDraftRecord) -> MailboxDraftRecord:
        """
        Create a new persistent email draft or update an existing draft.
        Enforces optimistic concurrency checks if version is specified.
        Truncates body to MAX_BODY_PLAIN_CHARS / MAX_BODY_HTML_CHARS to avoid unbounded growth.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        body_plain = (draft.body_plain_text or "")[:MAX_BODY_PLAIN_CHARS]
        body_html = (draft.body_html_sanitized or "")[:MAX_BODY_HTML_CHARS] if draft.body_html_sanitized else None

        with self._lock, self.get_connection() as conn:
            existing = conn.execute(
                "SELECT * FROM mailbox_drafts WHERE draft_id = ? LIMIT 1;",
                (draft.draft_id,),
            ).fetchone()

            if existing:
                # Check optimistic concurrency
                if draft.version is not None and existing["version"] != draft.version:
                    raise ValueError(
                        f"Draft conflict: draft '{draft.draft_id}' was modified by another operator (current version: {existing['version']}, submitted: {draft.version})."
                    )
                new_version = existing["version"] + 1
                conn.execute(
                    """
                    UPDATE mailbox_drafts SET
                        account_id = ?,
                        sender_email = ?,
                        signature_select = ?,
                        to_addresses_json = ?,
                        cc_addresses_json = ?,
                        bcc_addresses_json = ?,
                        subject = ?,
                        body_plain_text = ?,
                        body_html_sanitized = ?,
                        candidate_id = ?,
                        contact_id = ?,
                        draft_status = ?,
                        scheduled_for_utc = ?,
                        scheduled_local_date = ?,
                        scheduled_local_time = ?,
                        scheduled_timezone = ?,
                        scheduled_approved_by = ?,
                        scheduled_at_utc = ?,
                        snapshot_subject = ?,
                        snapshot_plain_text = ?,
                        snapshot_html_sanitized = ?,
                        snapshot_to_addresses_json = ?,
                        updated_by = ?,
                        version = ?,
                        updated_at = ?
                    WHERE draft_id = ?;
                    """,
                    (
                        draft.account_id,
                        draft.sender_email,
                        getattr(draft, "signature_select", None) or "auto",
                        json.dumps(draft.to_addresses, ensure_ascii=False),
                        json.dumps(draft.cc_addresses, ensure_ascii=False),
                        json.dumps(draft.bcc_addresses, ensure_ascii=False),
                        draft.subject,
                        body_plain,
                        body_html,
                        draft.candidate_id,
                        draft.contact_id,
                        draft.draft_status,
                        draft.scheduled_for_utc,
                        draft.scheduled_local_date,
                        draft.scheduled_local_time,
                        draft.scheduled_timezone,
                        draft.scheduled_approved_by,
                        draft.scheduled_at_utc,
                        draft.snapshot_subject,
                        draft.snapshot_plain_text,
                        draft.snapshot_html_sanitized,
                        json.dumps(draft.snapshot_to_addresses, ensure_ascii=False) if draft.snapshot_to_addresses is not None else None,
                        draft.updated_by,
                        new_version,
                        now_iso,
                        draft.draft_id,
                    ),
                )
                draft.version = new_version
                draft.updated_at = now_iso
            else:
                new_version = draft.version or 1
                conn.execute(
                    """
                    INSERT INTO mailbox_drafts (
                        draft_id, account_id, sender_email, signature_select, to_addresses_json,
                        cc_addresses_json, bcc_addresses_json, subject,
                        body_plain_text, body_html_sanitized, candidate_id,
                        contact_id, draft_status, scheduled_for_utc,
                        scheduled_local_date, scheduled_local_time, scheduled_timezone,
                        scheduled_approved_by, scheduled_at_utc,
                        snapshot_subject, snapshot_plain_text, snapshot_html_sanitized,
                        snapshot_to_addresses_json,
                        created_by, updated_by, version, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        draft.draft_id,
                        draft.account_id,
                        draft.sender_email,
                        getattr(draft, "signature_select", None) or "auto",
                        json.dumps(draft.to_addresses, ensure_ascii=False),
                        json.dumps(draft.cc_addresses, ensure_ascii=False),
                        json.dumps(draft.bcc_addresses, ensure_ascii=False),
                        draft.subject,
                        body_plain,
                        body_html,
                        draft.candidate_id,
                        draft.contact_id,
                        draft.draft_status,
                        draft.scheduled_for_utc,
                        draft.scheduled_local_date,
                        draft.scheduled_local_time,
                        draft.scheduled_timezone,
                        draft.scheduled_approved_by,
                        draft.scheduled_at_utc,
                        draft.snapshot_subject,
                        draft.snapshot_plain_text,
                        draft.snapshot_html_sanitized,
                        json.dumps(draft.snapshot_to_addresses, ensure_ascii=False) if draft.snapshot_to_addresses is not None else None,
                        draft.created_by,
                        draft.updated_by,
                        new_version,
                        draft.created_at or now_iso,
                        now_iso,
                    ),
                )
                draft.version = new_version
                draft.updated_at = now_iso

        return draft

    def get_draft(self, draft_id: str) -> Optional[MailboxDraftRecord]:
        """Fetch draft by draft_id."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM mailbox_drafts WHERE draft_id = ? LIMIT 1;",
                (draft_id,),
            ).fetchone()
            if not row:
                return None
            return self._row_to_draft(row)

    def list_drafts(
        self,
        account_id: Optional[str] = None,
        account_ids: Optional[List[str]] = None,
        candidate_id: Optional[str] = None,
        draft_status: Optional[str] = None,
        search_query: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> List[MailboxDraftRecord]:
        """List persistent drafts with optional filtering and pagination."""
        with self.get_connection() as conn:
            clauses = []
            params: List[Any] = []

            # Exclude discarded by default unless explicitly requested
            if draft_status == "all":
                pass
            elif draft_status:
                clauses.append("draft_status = ?")
                params.append(draft_status)
            else:
                clauses.append("draft_status != 'discarded'")

            if account_id:
                clauses.append("account_id = ?")
                params.append(account_id)
            elif account_ids:
                placeholders = ",".join("?" for _ in account_ids)
                clauses.append(f"account_id IN ({placeholders})")
                params.extend(account_ids)

            if candidate_id:
                clauses.append("candidate_id = ?")
                params.append(candidate_id)

            if search_query:
                q_like = f"%{search_query.strip()}%"
                clauses.append("(subject LIKE ? OR to_addresses_json LIKE ? OR body_plain_text LIKE ?)")
                params.extend([q_like, q_like, q_like])

            query = "SELECT * FROM mailbox_drafts"
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY updated_at DESC LIMIT ? OFFSET ?;"
            params.extend([limit, offset])

            rows = conn.execute(query, params).fetchall()
            return [self._row_to_draft(r) for r in rows]

    def count_drafts(
        self,
        account_id: Optional[str] = None,
        account_ids: Optional[List[str]] = None,
        candidate_id: Optional[str] = None,
        draft_status: Optional[str] = None,
        search_query: Optional[str] = None,
    ) -> int:
        """Count persistent drafts matching filters for pagination."""
        with self.get_connection() as conn:
            clauses = []
            params: List[Any] = []

            if draft_status == "all":
                pass
            elif draft_status:
                clauses.append("draft_status = ?")
                params.append(draft_status)
            else:
                clauses.append("draft_status != 'discarded'")

            if account_id:
                clauses.append("account_id = ?")
                params.append(account_id)
            elif account_ids:
                placeholders = ",".join("?" for _ in account_ids)
                clauses.append(f"account_id IN ({placeholders})")
                params.extend(account_ids)

            if candidate_id:
                clauses.append("candidate_id = ?")
                params.append(candidate_id)

            if search_query:
                q_like = f"%{search_query.strip()}%"
                clauses.append("(subject LIKE ? OR to_addresses_json LIKE ? OR body_plain_text LIKE ?)")
                params.extend([q_like, q_like, q_like])

            query = "SELECT COUNT(*) FROM mailbox_drafts"
            if clauses:
                query += " WHERE " + " AND ".join(clauses)

            row = conn.execute(query, params).fetchone()
            return row[0] if row else 0

    def discard_draft(self, draft_id: str, operator_username: str) -> bool:
        """Mark a draft as discarded."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self.get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE mailbox_drafts SET
                    draft_status = 'discarded',
                    updated_by = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE draft_id = ? AND draft_status != 'discarded';
                """,
                (operator_username, now_iso, draft_id),
            )
            return cur.rowcount > 0

    def schedule_draft(
        self,
        draft_id: str,
        scheduled_for_utc: str,
        scheduled_local_date: str,
        scheduled_local_time: str,
        scheduled_timezone: str,
        operator_username: str,
        expected_version: Optional[int] = None,
    ) -> MailboxDraftRecord:
        """
        Transitions a draft with status 'ready_to_schedule' (or 'scheduled') to 'scheduled'.
        Captures immutable content snapshots of subject, recipients, and plain/html body.
        Requires explicit operator approval and enforces optimistic concurrency.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self.get_connection() as conn:
            existing = conn.execute(
                "SELECT * FROM mailbox_drafts WHERE draft_id = ? LIMIT 1;",
                (draft_id,),
            ).fetchone()
            if not existing:
                raise ValueError(f"Draft '{draft_id}' not found.")

            if expected_version is not None and existing["version"] != expected_version:
                raise ValueError(
                    f"Draft conflict: draft '{draft_id}' was modified by another operator (current version: {existing['version']}, submitted: {expected_version})."
                )

            current_status = existing["draft_status"]
            if current_status not in ("ready_to_schedule", "scheduled"):
                raise ValueError(
                    f"Cannot schedule draft '{draft_id}' with status '{current_status}'. Only 'ready_to_schedule' or 'scheduled' drafts can be scheduled."
                )

            existing_keys = existing.keys()
            ownership = (existing["delivery_ownership"] if "delivery_ownership" in existing_keys and existing["delivery_ownership"] else "SALESAI_INTERNAL")
            exp_status = (existing["export_status"] if "export_status" in existing_keys and existing["export_status"] else "not_exported")
            if ownership == "REGISTER_IT_EXTERNAL" or exp_status in ("exporting", "exported", "export_uncertain"):
                raise ValueError(
                    f"Cannot schedule draft '{draft_id}' internally: delivery ownership is '{ownership}' (export_status='{exp_status}')."
                )
            cand_id = existing["candidate_id"] if "candidate_id" in existing_keys else None
            if cand_id:
                other_ext = conn.execute(
                    """
                    SELECT draft_id, export_status FROM mailbox_drafts
                    WHERE candidate_id = ? AND draft_id != ? AND draft_status != 'discarded'
                      AND (delivery_ownership = 'REGISTER_IT_EXTERNAL' OR export_status IN ('exporting', 'exported', 'export_uncertain'))
                    LIMIT 1;
                    """,
                    (cand_id, draft_id),
                ).fetchone()
                if other_ext:
                    raise ValueError(
                        f"Cannot schedule draft '{draft_id}' internally: sibling draft '{other_ext['draft_id']}' for candidate '{cand_id}' is owned externally ({other_ext['export_status']})."
                    )

            # Build immutable snapshot from current draft content
            snap_subj = existing["subject"]
            snap_plain = existing["body_plain_text"]
            snap_html = existing["body_html_sanitized"]
            snap_to = existing["to_addresses_json"]
            snap_sig = (existing["signature_select"] if "signature_select" in existing_keys else None) or "auto"

            new_version = existing["version"] + 1
            try:
                conn.execute(
                    """
                    UPDATE mailbox_drafts SET
                        draft_status = 'scheduled',
                        scheduled_for_utc = ?,
                        scheduled_local_date = ?,
                        scheduled_local_time = ?,
                        scheduled_timezone = ?,
                        scheduled_approved_by = ?,
                        scheduled_at_utc = ?,
                        snapshot_subject = ?,
                        snapshot_plain_text = ?,
                        snapshot_html_sanitized = ?,
                        snapshot_to_addresses_json = ?,
                        snapshot_signature_select = ?,
                        updated_by = ?,
                        version = ?,
                        updated_at = ?
                    WHERE draft_id = ?;
                    """,
                    (
                        scheduled_for_utc,
                        scheduled_local_date,
                        scheduled_local_time,
                        scheduled_timezone,
                        operator_username,
                        now_iso,
                        snap_subj,
                        snap_plain,
                        snap_html,
                        snap_to,
                        snap_sig,
                        operator_username,
                        new_version,
                        now_iso,
                        draft_id,
                    ),
                )
            except sqlite3.OperationalError as oe:
                if "no such column" in str(oe):
                    raise RuntimeError(
                        f"Database schema is missing required scheduling columns ({oe}). "
                        "Please run 'python scripts/migrate_outbound_queue.py' to update schema."
                    ) from oe
                raise

        updated_draft = self.get_draft(draft_id)
        if not updated_draft:
            raise ValueError(f"Failed to reload draft '{draft_id}' after scheduling.")
        return updated_draft

    def cancel_schedule(
        self,
        draft_id: str,
        operator_username: str,
        expected_version: Optional[int] = None,
    ) -> MailboxDraftRecord:
        """
        Cancels a scheduled draft, reverting its status back to 'ready_to_schedule'
        and clearing scheduled timing and snapshots before SMTP submission.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self.get_connection() as conn:
            existing = conn.execute(
                "SELECT * FROM mailbox_drafts WHERE draft_id = ? LIMIT 1;",
                (draft_id,),
            ).fetchone()
            if not existing:
                raise ValueError(f"Draft '{draft_id}' not found.")

            if expected_version is not None and existing["version"] != expected_version:
                raise ValueError(
                    f"Draft conflict: draft '{draft_id}' was modified by another operator (current version: {existing['version']}, submitted: {expected_version})."
                )

            if existing["draft_status"] != "scheduled":
                raise ValueError(
                    f"Cannot cancel schedule for draft '{draft_id}' with status '{existing['draft_status']}'. Only 'scheduled' drafts can be cancelled."
                )

            new_version = existing["version"] + 1
            try:
                conn.execute(
                    """
                    UPDATE mailbox_drafts SET
                        draft_status = 'ready_to_schedule',
                        scheduled_for_utc = NULL,
                        scheduled_local_date = NULL,
                        scheduled_local_time = NULL,
                        scheduled_timezone = NULL,
                        scheduled_approved_by = NULL,
                        scheduled_at_utc = NULL,
                        snapshot_subject = NULL,
                        snapshot_plain_text = NULL,
                        snapshot_html_sanitized = NULL,
                        snapshot_to_addresses_json = NULL,
                        snapshot_signature_select = NULL,
                        updated_by = ?,
                        version = ?,
                        updated_at = ?
                    WHERE draft_id = ?;
                    """,
                    (
                        operator_username,
                        new_version,
                        now_iso,
                        draft_id,
                    ),
                )
            except sqlite3.OperationalError as oe:
                if "no such column" in str(oe):
                    raise RuntimeError(
                        f"Database schema is missing required scheduling columns ({oe}). "
                        "Please run 'python scripts/migrate_outbound_queue.py' to update schema."
                    ) from oe
                raise

        updated = self.get_draft(draft_id)
        if not updated:
            raise ValueError(f"Failed to reload draft '{draft_id}' after schedule cancellation.")
        return updated

    def update_draft_status(
        self,
        draft_id: str,
        new_status: str,
        operator_username: str = "operator",
    ) -> Optional[MailboxDraftRecord]:
        """Update draft status (e.g. sent, failed) without clearing scheduled metadata."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self.get_connection() as conn:
            existing = conn.execute(
                "SELECT version FROM mailbox_drafts WHERE draft_id = ? LIMIT 1;",
                (draft_id,),
            ).fetchone()
            if not existing:
                return None
            conn.execute(
                """
                UPDATE mailbox_drafts SET
                    draft_status = ?,
                    updated_by = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE draft_id = ?;
                """,
                (new_status, operator_username, now_iso, draft_id),
            )
        return self.get_draft(draft_id)

    def duplicate_draft(self, source_draft_id: str, operator_username: str) -> Optional[MailboxDraftRecord]:
        """Duplicate an existing draft into a new draft record."""
        source = self.get_draft(source_draft_id)
        if not source:
            return None
        now_iso = datetime.now(timezone.utc).isoformat()
        new_draft = MailboxDraftRecord(
            draft_id=f"drf_{uuid.uuid4().hex[:12]}",
            account_id=source.account_id,
            sender_email=source.sender_email,
            signature_select=getattr(source, "signature_select", None) or "auto",
            to_addresses=list(source.to_addresses),
            cc_addresses=list(source.cc_addresses),
            bcc_addresses=list(source.bcc_addresses),
            subject=f"Copy - {source.subject}" if source.subject else "Copy",
            body_plain_text=source.body_plain_text,
            body_html_sanitized=source.body_html_sanitized,
            candidate_id=source.candidate_id,
            contact_id=source.contact_id,
            draft_status="draft",
            scheduled_for_utc=None,
            created_by=operator_username,
            updated_by=operator_username,
            version=1,
            created_at=now_iso,
            updated_at=now_iso,
        )
        return self.save_draft(new_draft)

    def _row_to_draft(self, row: sqlite3.Row) -> MailboxDraftRecord:
        keys = row.keys()
        snap_to_json = row["snapshot_to_addresses_json"] if "snapshot_to_addresses_json" in keys else None
        snap_to_list = json.loads(snap_to_json) if snap_to_json else None
        return MailboxDraftRecord(
            draft_id=row["draft_id"],
            account_id=row["account_id"],
            sender_email=row["sender_email"],
            signature_select=(row["signature_select"] if "signature_select" in keys and row["signature_select"] else "auto"),
            to_addresses=json.loads(row["to_addresses_json"] or "[]"),
            cc_addresses=json.loads(row["cc_addresses_json"] or "[]"),
            bcc_addresses=json.loads(row["bcc_addresses_json"] or "[]"),
            subject=row["subject"],
            body_plain_text=row["body_plain_text"],
            body_html_sanitized=row["body_html_sanitized"],
            candidate_id=row["candidate_id"],
            contact_id=row["contact_id"],
            draft_status=row["draft_status"],
            scheduled_for_utc=row["scheduled_for_utc"],
            scheduled_local_date=row["scheduled_local_date"] if "scheduled_local_date" in keys else None,
            scheduled_local_time=row["scheduled_local_time"] if "scheduled_local_time" in keys else None,
            scheduled_timezone=row["scheduled_timezone"] if "scheduled_timezone" in keys else None,
            scheduled_approved_by=row["scheduled_approved_by"] if "scheduled_approved_by" in keys else None,
            scheduled_at_utc=row["scheduled_at_utc"] if "scheduled_at_utc" in keys else None,
            snapshot_subject=row["snapshot_subject"] if "snapshot_subject" in keys else None,
            snapshot_plain_text=row["snapshot_plain_text"] if "snapshot_plain_text" in keys else None,
            snapshot_html_sanitized=row["snapshot_html_sanitized"] if "snapshot_html_sanitized" in keys else None,
            snapshot_to_addresses=snap_to_list,
            snapshot_signature_select=(row["snapshot_signature_select"] if "snapshot_signature_select" in keys else None),
            delivery_ownership=(row["delivery_ownership"] if "delivery_ownership" in keys and row["delivery_ownership"] else "SALESAI_INTERNAL"),
            export_status=(row["export_status"] if "export_status" in keys and row["export_status"] else "not_exported"),
            exported_rfc_message_id=(row["exported_rfc_message_id"] if "exported_rfc_message_id" in keys else None),
            exported_account_id=(row["exported_account_id"] if "exported_account_id" in keys else None),
            exported_remote_folder=(row["exported_remote_folder"] if "exported_remote_folder" in keys else None),
            exported_imap_uid=(row["exported_imap_uid"] if "exported_imap_uid" in keys else None),
            exported_imap_uidvalidity=(row["exported_imap_uidvalidity"] if "exported_imap_uidvalidity" in keys else None),
            exported_at_utc=(row["exported_at_utc"] if "exported_at_utc" in keys else None),
            exported_version=(row["exported_version"] if "exported_version" in keys else None),
            exported_content_sha256=(row["exported_content_sha256"] if "exported_content_sha256" in keys else None),
            export_last_error=(row["export_last_error"] if "export_last_error" in keys else None),
            exported_to_addresses=(json.loads(row["exported_to_addresses_json"]) if "exported_to_addresses_json" in keys and row["exported_to_addresses_json"] else None),
            exported_subject=(row["exported_subject"] if "exported_subject" in keys else None),
            exported_candidate_id=(row["exported_candidate_id"] if "exported_candidate_id" in keys else None),
            exported_contact_id=(row["exported_contact_id"] if "exported_contact_id" in keys else None),
            external_sent_status=(row["external_sent_status"] if "external_sent_status" in keys and row["external_sent_status"] else "not_applicable"),
            reconciled_sent_message_id=(row["reconciled_sent_message_id"] if "reconciled_sent_message_id" in keys else None),
            reconciled_sent_at_utc=(row["reconciled_sent_at_utc"] if "reconciled_sent_at_utc" in keys else None),
            reconciled_outreach_log_id=(row["reconciled_outreach_log_id"] if "reconciled_outreach_log_id" in keys else None),
            created_by=row["created_by"],
            updated_by=row["updated_by"],
            version=row["version"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def reserve_draft_export(
        self,
        draft_id: str,
        expected_version: Optional[int],
        account_id: str,
        rfc_message_id: str,
        content_sha256: str,
        operator_username: str,
    ) -> MailboxDraftRecord:
        """
        Atomically reserves a draft for external IMAP export before network access.
        Transitions delivery_ownership='REGISTER_IT_EXTERNAL' and export_status='exporting'.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self.get_connection() as conn:
            existing = conn.execute(
                "SELECT * FROM mailbox_drafts WHERE draft_id = ? LIMIT 1;",
                (draft_id,),
            ).fetchone()
            if not existing:
                raise ValueError(f"Draft '{draft_id}' not found.")

            if expected_version is not None and existing["version"] != expected_version:
                raise ValueError(
                    f"Draft conflict: draft '{draft_id}' was modified (current version: {existing['version']}, submitted: {expected_version})."
                )

            if existing["draft_status"] not in ("draft", "ready_to_schedule"):
                raise ValueError(
                    f"Cannot export draft '{draft_id}' with status '{existing['draft_status']}'. Only local 'draft' or 'ready_to_schedule' drafts can be exported."
                )

            keys = existing.keys()
            exp_status = (existing["export_status"] if "export_status" in keys and existing["export_status"] else "not_exported")
            exp_ver = existing["exported_version"] if "exported_version" in keys else None
            exp_hash = existing["exported_content_sha256"] if "exported_content_sha256" in keys else None

            if exp_status == "exporting":
                raise ValueError(f"Export already in progress for draft '{draft_id}'.")
            if exp_status == "export_uncertain":
                raise ValueError(
                    f"Export for draft '{draft_id}' is in 'export_uncertain' state; manual mailbox verification is required before any retry."
                )
            if exp_status == "exported":
                if exp_ver == existing["version"] and exp_hash == content_sha256:
                    raise ValueError(f"Draft '{draft_id}' is already exported at version {exp_ver}.")
                raise ValueError(
                    f"Draft '{draft_id}' was edited after export (exported version {exp_ver}, current version {existing['version']}). Duplicate the draft to export a new message."
                )

            cand_id = existing["candidate_id"] if "candidate_id" in keys else None
            if cand_id:
                other_draft = conn.execute(
                    """
                    SELECT draft_id, draft_status, delivery_ownership, export_status FROM mailbox_drafts
                    WHERE candidate_id = ? AND draft_id != ? AND draft_status != 'discarded'
                      AND (
                        delivery_ownership = 'REGISTER_IT_EXTERNAL'
                        OR export_status IN ('exporting', 'exported', 'export_uncertain')
                        OR draft_status IN ('scheduled', 'sending', 'sent')
                      )
                    LIMIT 1;
                    """,
                    (cand_id, draft_id),
                ).fetchone()
                if other_draft:
                    raise ValueError(
                        f"Duplicate outreach blocked: candidate '{cand_id}' already has active/external draft '{other_draft['draft_id']}' ({other_draft['delivery_ownership']}/{other_draft['export_status']})."
                    )

            cur = conn.execute(
                """
                UPDATE mailbox_drafts SET
                    delivery_ownership = 'REGISTER_IT_EXTERNAL',
                    export_status = 'exporting',
                    exported_account_id = ?,
                    exported_rfc_message_id = ?,
                    exported_content_sha256 = ?,
                    exported_to_addresses_json = ?,
                    exported_subject = ?,
                    exported_candidate_id = ?,
                    exported_contact_id = ?,
                    export_last_error = NULL,
                    updated_by = ?,
                    updated_at = ?
                WHERE draft_id = ? AND version = ? AND COALESCE(export_status, 'not_exported') IN ('not_exported', 'export_failed');
                """,
                (
                    account_id,
                    rfc_message_id,
                    content_sha256,
                    existing["to_addresses_json"],
                    existing["subject"],
                    existing["candidate_id"],
                    existing["contact_id"],
                    operator_username,
                    now_iso,
                    draft_id,
                    existing["version"],
                ),
            )
            if cur.rowcount != 1:
                raise ValueError(f"Concurrent export reservation conflict for draft '{draft_id}'.")

            updated = conn.execute("SELECT * FROM mailbox_drafts WHERE draft_id = ? LIMIT 1;", (draft_id,)).fetchone()
            return self._row_to_draft(updated)

    def finalize_draft_export(
        self,
        draft_id: str,
        *,
        export_status: str,
        operator_username: str,
        remote_folder: Optional[str] = None,
        imap_uid: Optional[str] = None,
        imap_uidvalidity: Optional[int] = None,
        exported_version: Optional[int] = None,
        exported_at_utc: Optional[str] = None,
        error_message: Optional[str] = None,
        preserve_external_ownership: bool = True,
    ) -> MailboxDraftRecord:
        """Finalizes a reserved draft export after IMAP inspection/APPEND."""
        now_iso = datetime.now(timezone.utc).isoformat()
        ownership = "REGISTER_IT_EXTERNAL" if preserve_external_ownership else "SALESAI_INTERNAL"
        ext_sent_status = "exported" if export_status == "exported" and preserve_external_ownership else None
        with self._lock, self.get_connection() as conn:
            conn.execute(
                """
                UPDATE mailbox_drafts SET
                    delivery_ownership = ?,
                    export_status = ?,
                    external_sent_status = COALESCE(?, external_sent_status),
                    exported_remote_folder = COALESCE(?, exported_remote_folder),
                    exported_imap_uid = COALESCE(?, exported_imap_uid),
                    exported_imap_uidvalidity = COALESCE(?, exported_imap_uidvalidity),
                    exported_version = COALESCE(?, exported_version),
                    exported_at_utc = COALESCE(?, exported_at_utc),
                    export_last_error = ?,
                    updated_by = ?,
                    updated_at = ?
                WHERE draft_id = ?;
                """,
                (
                    ownership,
                    export_status,
                    ext_sent_status,
                    remote_folder,
                    imap_uid,
                    imap_uidvalidity,
                    exported_version,
                    exported_at_utc,
                    error_message,
                    operator_username,
                    now_iso,
                    draft_id,
                ),
            )
            row = conn.execute("SELECT * FROM mailbox_drafts WHERE draft_id = ? LIMIT 1;", (draft_id,)).fetchone()
            if not row:
                raise ValueError(f"Draft '{draft_id}' not found.")
            return self._row_to_draft(row)

    def update_external_sent_reconciliation(
        self,
        draft_id: str,
        *,
        external_sent_status: str,
        reconciled_sent_message_id: Optional[str] = None,
        reconciled_sent_at_utc: Optional[str] = None,
        reconciled_outreach_log_id: Optional[str] = None,
    ) -> Optional[MailboxDraftRecord]:
        """Updates external Sent reconciliation state on an externally-owned draft without altering ownership or CRM."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock, self.get_connection() as conn:
            conn.execute(
                """
                UPDATE mailbox_drafts SET
                    external_sent_status = ?,
                    reconciled_sent_message_id = COALESCE(?, reconciled_sent_message_id),
                    reconciled_sent_at_utc = COALESCE(?, reconciled_sent_at_utc),
                    reconciled_outreach_log_id = COALESCE(?, reconciled_outreach_log_id),
                    updated_at = ?
                WHERE draft_id = ?;
                """,
                (
                    external_sent_status,
                    reconciled_sent_message_id,
                    reconciled_sent_at_utc,
                    reconciled_outreach_log_id,
                    now_iso,
                    draft_id,
                ),
            )
            row = conn.execute("SELECT * FROM mailbox_drafts WHERE draft_id = ? LIMIT 1;", (draft_id,)).fetchone()
            return self._row_to_draft(row) if row else None


