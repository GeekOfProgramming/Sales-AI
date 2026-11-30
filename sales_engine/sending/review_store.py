import os
import json
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional, Set, Tuple, Union

from sales_engine.db_resolver import (
    DatabaseResolutionError,
    ResolutionPolicy,
    enforce_protected_roots,
    resolve_database_path,
)

from sales_engine.sending.schemas import (
    StoredDraft,
    ReviewEvent,
    SendAttempt,
    SuppressionEntry,
)
from sales_engine.sending.sanitizer import sanitize_error_message

def _lookup_env_case_aware(env_map: Mapping[str, str], key: str) -> Optional[str]:
    if key in env_map:
        return env_map[key]
    if os.name == "nt":
        target = key.upper()
        for existing_key, val in env_map.items():
            if isinstance(existing_key, str) and existing_key.upper() == target:
                return val
    return None


def get_default_db_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """
    Resolve standalone ReviewStore default path preserving historical P-4 contract:
    SALES_OUTREACH_DB > Path("data/sales_outreach.db") (cwd-relative).
    Preserves empty-string fall-through; fails closed on whitespace-only values.
    """
    env_map = os.environ if env is None else env
    env_path = _lookup_env_case_aware(env_map, "SALES_OUTREACH_DB")
    if env_path is not None and env_path != "":
        if not env_path.strip():
            raise DatabaseResolutionError(
                "Configured ReviewStore environment variable 'SALES_OUTREACH_DB' cannot be whitespace-only."
            )
        return Path(env_path)
    return Path("data/sales_outreach.db")

DEFAULT_DB_PATH = Path("data/sales_outreach.db")


class ReviewStore:
    """
    SQLite-backed store for draft review queue, revision history,
    review events audit trail, and sending attempts.
    """

    def __init__(
        self,
        db_path: Optional[Path | str] = None,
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
                    raise DatabaseResolutionError("ReviewStore db_path cannot be whitespace-only.")
            self.db_path = Path(db_path) if db_path else get_default_db_path()
            if protected_roots is not None:
                enforce_protected_roots(
                    self.db_path,
                    protected_roots=protected_roots,
                    label="db_path",
                )

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @contextmanager
    def _immediate_transaction(self, conn: Optional[sqlite3.Connection] = None):
        """Executes within an existing transaction `conn` or acquires a fresh BEGIN IMMEDIATE transaction."""
        if conn is not None:
            yield conn
            return
        tx_conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        tx_conn.row_factory = sqlite3.Row
        try:
            tx_conn.execute("PRAGMA journal_mode = WAL;")
            tx_conn.execute("PRAGMA foreign_keys = ON;")
            tx_conn.execute("BEGIN IMMEDIATE;")
            try:
                yield tx_conn
            except Exception:
                tx_conn.execute("ROLLBACK;")
                raise
            else:
                tx_conn.execute("COMMIT;")
        finally:
            tx_conn.close()

    def _init_db(self):
        with self._lock, self._get_connection() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS drafts (
                    draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    lead_id TEXT NOT NULL,
                    contact_id TEXT NOT NULL,
                    recipient_name TEXT NOT NULL,
                    recipient_title TEXT,
                    recipient_email TEXT NOT NULL,
                    sender_email TEXT,
                    sender_name TEXT,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    service_used TEXT,
                    personalization_notes TEXT,
                    evidence_refs TEXT,
                    source_job_urls TEXT,
                    language TEXT DEFAULT 'en',
                    tone TEXT DEFAULT 'professional_concise',
                    prompt_version TEXT DEFAULT 'outreach_v1',
                    generation_model TEXT DEFAULT 'qwen2.5:1.5b',
                    approval_status TEXT NOT NULL,
                    send_status TEXT NOT NULL,
                    outreach_status TEXT NOT NULL,
                    candidate_id TEXT,
                    content_hash TEXT NOT NULL,
                    approved_content_hash TEXT,
                    reviewer TEXT,
                    review_note TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    approved_at TEXT,
                    sent_at TEXT,
                    PRIMARY KEY (draft_id, revision)
                );

                CREATE TABLE IF NOT EXISTS review_events (
                    event_id TEXT PRIMARY KEY,
                    draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    previous_status TEXT,
                    new_status TEXT NOT NULL,
                    reviewer TEXT NOT NULL,
                    review_note TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS send_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    send_key TEXT NOT NULL,
                    draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    provider TEXT NOT NULL,
                    recipient_email TEXT NOT NULL,
                    sender_email TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error_type TEXT,
                    error_message TEXT,
                    provider_message_id TEXT,
                    attempted_at TEXT NOT NULL,
                    completed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_send_attempts_key ON send_attempts(send_key);
                CREATE INDEX IF NOT EXISTS idx_send_attempts_status ON send_attempts(status);

                CREATE TABLE IF NOT EXISTS suppression_list (
                    suppression_id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    company_domain TEXT,
                    reason TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_suppression_email ON suppression_list(email);

                CREATE TABLE IF NOT EXISTS send_idempotency_locks (
                    send_key TEXT PRIMARY KEY,
                    draft_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    locked_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS manual_outreach_log (
                    log_id TEXT PRIMARY KEY,
                    candidate_id TEXT NOT NULL,
                    draft_id TEXT,
                    revision INTEGER,
                    contact_id TEXT,
                    recipient_email TEXT NOT NULL,
                    recipient_name TEXT,
                    subject TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'email',
                    logged_by TEXT NOT NULL DEFAULT 'local_operator',
                    external_ref TEXT,
                    operator_notes TEXT,
                    confirmed_sent_externally INTEGER NOT NULL DEFAULT 1,
                    logged_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_manual_log_cand ON manual_outreach_log(candidate_id);
                CREATE INDEX IF NOT EXISTS idx_manual_log_email ON manual_outreach_log(recipient_email);
                CREATE INDEX IF NOT EXISTS idx_manual_log_draft ON manual_outreach_log(draft_id);
                CREATE INDEX IF NOT EXISTS idx_manual_log_ext_ref ON manual_outreach_log(external_ref);

            """)

            # Additive migration: check if sender_name column exists in drafts table
            cur = conn.execute("PRAGMA table_info(drafts)")
            col_names = [r["name"] for r in cur.fetchall()]
            if "sender_name" not in col_names:
                conn.execute("ALTER TABLE drafts ADD COLUMN sender_name TEXT")

            if "candidate_id" not in col_names:
                conn.execute("ALTER TABLE drafts ADD COLUMN candidate_id TEXT")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_drafts_candidate ON drafts(candidate_id)")


            # Additive migration: check if unique indexes for manual_outreach_log can be created safely
            try:
                conn.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_manual_log_ext_ref
                    ON manual_outreach_log(recipient_email, external_ref)
                    WHERE external_ref IS NOT NULL AND external_ref != ''
                """)
            except sqlite3.OperationalError:
                # If legacy duplicates exist, index creation is skipped safely without aborting initialization
                pass

            try:
                conn.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_manual_log_draft_email
                    ON manual_outreach_log(draft_id, recipient_email)
                    WHERE draft_id IS NOT NULL AND draft_id != ''
                """)
            except sqlite3.OperationalError:
                pass

            # FLOW-02 Additive migration: columns for manual Thunderbird dispatches and future IMAP sync
            try:
                cur_ml = conn.execute("PRAGMA table_info(manual_outreach_log)")
                ml_cols = [r["name"] for r in cur_ml.fetchall()]
                new_cols = [
                    ("sender_account", "TEXT"),
                    ("sent_at", "TEXT"),
                    ("source", "TEXT DEFAULT 'operator_manual_confirmation'"),
                    ("verification_status", "TEXT DEFAULT 'manually_confirmed'"),
                    ("client_app", "TEXT DEFAULT 'thunderbird'"),
                    ("is_voided", "INTEGER DEFAULT 0"),
                    ("voided_reason", "TEXT"),
                    ("voided_at", "TEXT"),
                    ("voided_by", "TEXT"),
                    ("imap_reconciliation_status", "TEXT DEFAULT 'pending_sync'"),
                    ("imap_message_id", "TEXT"),
                    ("imap_uid", "TEXT"),
                    ("imap_folder", "TEXT"),
                    ("imap_uidvalidity", "TEXT"),
                    ("imap_matched_at", "TEXT"),
                    ("conversation_id", "TEXT"),
                    ("actual_subject", "TEXT"),
                    ("actual_body", "TEXT"),
                ]
                for col_name, col_def in new_cols:
                    if col_name not in ml_cols:
                        conn.execute(f"ALTER TABLE manual_outreach_log ADD COLUMN {col_name} {col_def}")
            except Exception:
                pass

    def save_draft(self, draft: StoredDraft) -> StoredDraft:
        with self._lock, self._get_connection() as conn:
            # Immutability and conflict verification
            cur = conn.execute(
                "SELECT send_status, content_hash FROM drafts WHERE draft_id = ? AND revision = ?",
                (draft.draft_id, draft.revision),
            )
            row = cur.fetchone()
            if row:
                existing_status = row["send_status"]
                existing_hash = row["content_hash"]
                if existing_status == "sent":
                    raise ValueError(
                        f"Cannot overwrite immutable sent draft revision: {draft.draft_id} r{draft.revision}"
                    )
                if existing_hash != draft.content_hash:
                    raise ValueError(
                        f"revision_conflict: Cannot overwrite existing revision {draft.revision} "
                        f"of draft {draft.draft_id} with different content; create a new revision instead."
                    )

            conn.execute(
                """
                INSERT OR REPLACE INTO drafts (
                    draft_id, revision, lead_id, contact_id,
                    recipient_name, recipient_title, recipient_email, sender_email, sender_name,
                    subject, body, service_used, personalization_notes,
                    evidence_refs, source_job_urls, language, tone,
                    prompt_version, generation_model,
                    approval_status, send_status, outreach_status, candidate_id,
                    content_hash, approved_content_hash, reviewer, review_note,
                    created_at, updated_at, approved_at, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft.draft_id,
                    draft.revision,
                    draft.lead_id,
                    draft.contact_id,
                    draft.recipient_name,
                    draft.recipient_title,
                    draft.recipient_email,
                    draft.sender_email,
                    draft.sender_name,
                    draft.subject,
                    draft.body,
                    draft.service_used,
                    draft.personalization_notes,
                    json.dumps(draft.evidence_refs or []),
                    json.dumps(draft.source_job_urls or []),
                    draft.language,
                    draft.tone,
                    draft.prompt_version,
                    draft.generation_model,
                    draft.approval_status,
                    draft.send_status,
                    draft.outreach_status,
                    getattr(draft, "candidate_id", None),
                    draft.content_hash,
                    draft.approved_content_hash,
                    draft.reviewer,
                    draft.review_note,
                    draft.created_at,
                    draft.updated_at,
                    draft.approved_at,
                    draft.sent_at,
                ),
            )
        return draft

    def get_draft(self, draft_id: str, revision: Optional[int] = None) -> Optional[StoredDraft]:
        with self._get_connection() as conn:
            if revision is not None:
                row = conn.execute(
                    "SELECT * FROM drafts WHERE draft_id = ? AND revision = ?",
                    (draft_id, revision),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM drafts WHERE draft_id = ? ORDER BY revision DESC LIMIT 1",
                    (draft_id,),
                ).fetchone()

        if not row:
            return None
        return self._row_to_draft(row)

    def list_drafts(
        self,
        filters: Optional[Dict[str, Any]] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[List[StoredDraft], int]:
        filters = filters or {}
        clauses = []
        params: List[Any] = []

        if "approval_status" in filters and filters["approval_status"]:
            clauses.append("approval_status = ?")
            params.append(filters["approval_status"])
        if "send_status" in filters and filters["send_status"]:
            clauses.append("send_status = ?")
            params.append(filters["send_status"])
        if "lead_id" in filters and filters["lead_id"]:
            clauses.append("lead_id = ?")
            params.append(filters["lead_id"])
        if "contact_id" in filters and filters["contact_id"]:
            clauses.append("contact_id = ?")
            params.append(filters["contact_id"])
        if "recipient_email" in filters and filters["recipient_email"]:
            clauses.append("recipient_email = ?")
            params.append(filters["recipient_email"].strip().lower())
        if "candidate_id" in filters and filters["candidate_id"]:
            cid = filters["candidate_id"]
            lead_ids = filters.get("lead_ids") or []
            # Strict candidate-draft isolation:
            # If draft has explicit candidate_id, it MUST match cid.
            # Legacy fallback: draft has candidate_id IS NULL and lead_id matches.
            # Conflicting candidate_id is never overridden by a lead_id match.
            all_match_ids = list(dict.fromkeys([cid] + lead_ids))
            placeholders = ", ".join("?" for _ in all_match_ids)
            clauses.append(f"(candidate_id = ? OR (candidate_id IS NULL AND lead_id IN ({placeholders})))")
            params.append(cid)
            params.extend(all_match_ids)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._get_connection() as conn:
            # Subquery to pick latest revision per draft_id
            count_sql = f"""
                SELECT COUNT(*) FROM (
                    SELECT draft_id, MAX(revision) as max_rev FROM drafts
                    {where_sql}
                    GROUP BY draft_id
                )
            """
            total = conn.execute(count_sql, params).fetchone()[0]

            query_sql = f"""
                SELECT d.* FROM drafts d
                INNER JOIN (
                    SELECT draft_id, MAX(revision) as max_rev FROM drafts
                    {where_sql}
                    GROUP BY draft_id
                ) latest ON d.draft_id = latest.draft_id AND d.revision = latest.max_rev
                ORDER BY d.created_at ASC, d.draft_id ASC
                LIMIT ? OFFSET ?
            """
            rows = conn.execute(query_sql, params + [limit, offset]).fetchall()

        return [self._row_to_draft(r) for r in rows], total

    def update_draft_status(
        self,
        draft_id: str,
        revision: int,
        approval_status: Optional[str] = None,
        send_status: Optional[str] = None,
        outreach_status: Optional[str] = None,
        approved_content_hash: Optional[str] = None,
        approved_at: Optional[str] = None,
        sent_at: Optional[str] = None,
        reviewer: Optional[str] = None,
        review_note: Optional[str] = None,
        conn: Optional[sqlite3.Connection] = None,
    ) -> Optional[StoredDraft]:
        now_iso = datetime.now(timezone.utc).isoformat()
        fields = ["updated_at = ?"]
        params: List[Any] = [now_iso]

        if approval_status is not None:
            fields.append("approval_status = ?")
            params.append(approval_status)
        if send_status is not None:
            fields.append("send_status = ?")
            params.append(send_status)
        if outreach_status is not None:
            fields.append("outreach_status = ?")
            params.append(outreach_status)
        if approved_content_hash is not None:
            fields.append("approved_content_hash = ?")
            params.append(approved_content_hash)
        if approved_at is not None:
            fields.append("approved_at = ?")
            params.append(approved_at)
        if sent_at is not None:
            fields.append("sent_at = ?")
            params.append(sent_at)
        if reviewer is not None:
            fields.append("reviewer = ?")
            params.append(reviewer)
        if review_note is not None:
            fields.append("review_note = ?")
            params.append(review_note)

        params.extend([draft_id, revision])

        def _exec(active_conn: sqlite3.Connection) -> Optional[StoredDraft]:
            cur = active_conn.execute(
                "SELECT send_status, approval_status, outreach_status FROM drafts WHERE draft_id = ? AND revision = ?",
                (draft_id, revision),
            )
            row = cur.fetchone()
            if row and row["send_status"] == "sent":
                # Sent revision is strictly terminal and immutable
                if send_status is not None and send_status != "sent":
                    raise ValueError(
                        f"invalid_state_transition: Cannot reset terminal send_status '{row['send_status']}' "
                        f"to '{send_status}' for draft {draft_id} r{revision}"
                    )
                if approval_status is not None and approval_status != row["approval_status"]:
                    raise ValueError(
                        f"invalid_state_transition: Cannot mutate approval_status for terminal sent draft "
                        f"{draft_id} r{revision}"
                    )
                if outreach_status is not None and outreach_status in ("draft_ready", "not_sent", "pending_review"):
                    raise ValueError(
                        f"invalid_state_transition: Cannot regress outreach_status for terminal sent draft "
                        f"{draft_id} r{revision}"
                    )

            active_conn.execute(
                f"UPDATE drafts SET {', '.join(fields)} WHERE draft_id = ? AND revision = ?",
                params,
            )
            updated_row = active_conn.execute(
                "SELECT * FROM drafts WHERE draft_id = ? AND revision = ?",
                (draft_id, revision),
            ).fetchone()
            return self._row_to_draft(updated_row) if updated_row else None

        if conn is not None:
            return _exec(conn)
        with self._lock, self._get_connection() as own_conn:
            return _exec(own_conn)

    def record_event(self, event: ReviewEvent):
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO review_events (
                    event_id, draft_id, revision, action,
                    previous_status, new_status, reviewer, review_note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.draft_id,
                    event.revision,
                    event.action,
                    event.previous_status,
                    event.new_status,
                    event.reviewer,
                    sanitize_error_message(event.review_note) if event.review_note else None,
                    event.created_at,
                ),
            )

    def list_events(self, draft_id: Optional[str] = None, limit: int = 100) -> List[ReviewEvent]:
        with self._get_connection() as conn:
            if draft_id:
                rows = conn.execute(
                    "SELECT * FROM review_events WHERE draft_id = ? ORDER BY created_at ASC LIMIT ?",
                    (draft_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM review_events ORDER BY created_at ASC LIMIT ?",
                    (limit,),
                ).fetchall()

        events = []
        for r in rows:
            events.append(
                ReviewEvent(
                    event_id=r["event_id"],
                    draft_id=r["draft_id"],
                    revision=r["revision"],
                    action=r["action"],
                    previous_status=r["previous_status"],
                    new_status=r["new_status"],
                    reviewer=r["reviewer"],
                    review_note=r["review_note"],
                    created_at=r["created_at"],
                )
            )
        return events

    def get_review_events(self, draft_id: str) -> List[ReviewEvent]:
        return self.list_events(draft_id=draft_id)

    def record_send_attempt(self, attempt: SendAttempt):
        from sales_engine.sending.sanitizer import sanitize_error_message
        sanitized_err = sanitize_error_message(attempt.error_message) if attempt.error_message else None
        with self._lock, self._get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO send_attempts (
                    attempt_id, send_key, draft_id, revision,
                    provider, recipient_email, sender_email, status,
                    error_type, error_message, provider_message_id,
                    attempted_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt.attempt_id,
                    attempt.send_key,
                    attempt.draft_id,
                    attempt.revision,
                    attempt.provider,
                    attempt.recipient_email,
                    attempt.sender_email,
                    attempt.status,
                    attempt.error_type,
                    sanitized_err,
                    attempt.provider_message_id,
                    attempt.attempted_at,
                    attempt.completed_at,
                ),
            )

    def get_send_attempts(self, draft_id: Optional[str] = None, limit: int = 100) -> List[SendAttempt]:
        with self._get_connection() as conn:
            if draft_id:
                rows = conn.execute(
                    "SELECT * FROM send_attempts WHERE draft_id = ? ORDER BY attempted_at DESC LIMIT ?",
                    (draft_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM send_attempts ORDER BY attempted_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()

        attempts = []
        for r in rows:
            attempts.append(
                SendAttempt(
                    attempt_id=r["attempt_id"],
                    send_key=r["send_key"],
                    draft_id=r["draft_id"],
                    revision=r["revision"],
                    provider=r["provider"],
                    recipient_email=r["recipient_email"],
                    sender_email=r["sender_email"],
                    status=r["status"],
                    error_type=r["error_type"],
                    error_message=r["error_message"],
                    provider_message_id=r["provider_message_id"],
                    attempted_at=r["attempted_at"],
                    completed_at=r["completed_at"],
                )
            )
        return attempts

    def has_successful_send(self, send_key: str) -> bool:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM send_attempts WHERE send_key = ? AND status = 'sent' LIMIT 1",
                (send_key,),
            ).fetchone()
            if row:
                return True
            # Also check if idempotency lock is permanently 'sent'
            lock_row = conn.execute(
                "SELECT 1 FROM send_idempotency_locks WHERE send_key = ? AND status = 'sent' LIMIT 1",
                (send_key,),
            ).fetchone()
            return bool(lock_row)

    def acquire_send_lock(self, send_key: str, draft_id: str, revision: int) -> bool:
        """
        Transactional idempotency & concurrency lock:
        Attempts to insert into send_idempotency_locks with status='sending'.
        Fails if another send is active or has already completed for this send_key.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._get_connection() as conn:
                try:
                    conn.execute(
                        """
                        INSERT INTO send_idempotency_locks (send_key, draft_id, revision, status, locked_at)
                        VALUES (?, ?, ?, 'sending', ?)
                        """,
                        (send_key, draft_id, revision, now_iso),
                    )
                    return True
                except sqlite3.IntegrityError:
                    return False

    def mark_send_lock_sent(self, send_key: str):
        with self._lock, self._get_connection() as conn:
            conn.execute(
                "UPDATE send_idempotency_locks SET status = 'sent' WHERE send_key = ?",
                (send_key,),
            )

    def release_send_lock(self, send_key: str):
        with self._lock, self._get_connection() as conn:
            conn.execute(
                "DELETE FROM send_idempotency_locks WHERE send_key = ? AND status != 'sent'",
                (send_key,),
            )

    @staticmethod
    def _row_to_draft(row: sqlite3.Row) -> StoredDraft:
        return StoredDraft(
            draft_id=row["draft_id"],
            revision=row["revision"],
            lead_id=row["lead_id"],
            contact_id=row["contact_id"],
            recipient_name=row["recipient_name"],
            recipient_title=row["recipient_title"],
            recipient_email=row["recipient_email"],
            sender_email=row["sender_email"],
            sender_name=row["sender_name"] if "sender_name" in row.keys() else None,
            subject=row["subject"],
            body=row["body"],
            service_used=row["service_used"] or "",
            personalization_notes=row["personalization_notes"],
            evidence_refs=json.loads(row["evidence_refs"]) if row["evidence_refs"] else [],
            source_job_urls=json.loads(row["source_job_urls"]) if row["source_job_urls"] else [],
            language=row["language"] or "en",
            tone=row["tone"] or "professional_concise",
            prompt_version=row["prompt_version"] or "outreach_v1",
            generation_model=row["generation_model"] or "qwen2.5:1.5b",
            approval_status=row["approval_status"],
            send_status=row["send_status"],
            outreach_status=row["outreach_status"],
            candidate_id=row["candidate_id"] if "candidate_id" in row.keys() else None,
            content_hash=row["content_hash"],
            approved_content_hash=row["approved_content_hash"],
            reviewer=row["reviewer"],
            review_note=row["review_note"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            approved_at=row["approved_at"],
            sent_at=row["sent_at"],
        )


    @staticmethod
    def _format_manual_log_entry(row: sqlite3.Row | Dict[str, Any], *, duplicate: bool = False) -> Dict[str, Any]:
        entry = dict(row)
        entry["duplicate"] = duplicate
        entry["conflict"] = False
        return entry

    def has_active_manual_outreach(
        self,
        *,
        candidate_id: Optional[str] = None,
        draft_id: Optional[str] = None,
        conn: Optional[sqlite3.Connection] = None,
    ) -> bool:
        """Returns True if an active (non-voided) manual outreach log exists for candidate_id or draft_id."""
        if not candidate_id and not draft_id:
            return False

        def _query(active_conn: sqlite3.Connection) -> bool:
            if candidate_id and draft_id:
                row = active_conn.execute(
                    """
                    SELECT 1 FROM manual_outreach_log
                    WHERE (is_voided IS NULL OR is_voided = 0)
                      AND (candidate_id = ? OR draft_id = ?)
                    LIMIT 1
                    """,
                    (candidate_id, draft_id),
                ).fetchone()
            elif candidate_id:
                row = active_conn.execute(
                    """
                    SELECT 1 FROM manual_outreach_log
                    WHERE (is_voided IS NULL OR is_voided = 0)
                      AND candidate_id = ?
                    LIMIT 1
                    """,
                    (candidate_id,),
                ).fetchone()
            else:
                row = active_conn.execute(
                    """
                    SELECT 1 FROM manual_outreach_log
                    WHERE (is_voided IS NULL OR is_voided = 0)
                      AND draft_id = ?
                    LIMIT 1
                    """,
                    (draft_id,),
                ).fetchone()
            return bool(row)

        if conn is not None:
            return _query(conn)
        with self._lock, self._get_connection() as own_conn:
            return _query(own_conn)

    def get_active_manual_outreach_candidate_ids(self, conn: Optional[sqlite3.Connection] = None) -> Set[str]:
        def _query(active_conn: sqlite3.Connection) -> Set[str]:
            rows = active_conn.execute(
                "SELECT DISTINCT candidate_id FROM manual_outreach_log WHERE (is_voided IS NULL OR is_voided = 0)"
            ).fetchall()
            return {str(r[0]) for r in rows if r[0]}

        if conn is not None:
            return _query(conn)
        with self._lock, self._get_connection() as own_conn:
            return _query(own_conn)

    def get_active_manual_outreach_draft_ids(self, conn: Optional[sqlite3.Connection] = None) -> Set[str]:
        def _query(active_conn: sqlite3.Connection) -> Set[str]:
            rows = active_conn.execute(
                "SELECT DISTINCT draft_id FROM manual_outreach_log WHERE (is_voided IS NULL OR is_voided = 0) AND draft_id IS NOT NULL AND draft_id != ''"
            ).fetchall()
            return {str(r[0]) for r in rows if r[0]}

        if conn is not None:
            return _query(conn)
        with self._lock, self._get_connection() as own_conn:
            return _query(own_conn)

    def get_manual_outreach_by_external_ref(
        self,
        external_ref: str,
        *,
        conn: Optional[sqlite3.Connection] = None,
    ) -> Optional[Dict[str, Any]]:
        clean_ref = external_ref.strip() if external_ref and external_ref.strip() else None
        if not clean_ref:
            return None

        def _query(active_conn: sqlite3.Connection) -> Optional[Dict[str, Any]]:
            row = active_conn.execute(
                "SELECT * FROM manual_outreach_log WHERE external_ref = ? LIMIT 1",
                (clean_ref,),
            ).fetchone()
            return dict(row) if row else None

        if conn is not None:
            return _query(conn)
        with self._lock, self._get_connection() as own_conn:
            return _query(own_conn)

    def check_duplicate_manual_outreach(
        self,
        candidate_id: str,
        recipient_email: str,
        draft_id: Optional[str] = None,
        external_ref: Optional[str] = None,
        *,
        include_voided: bool = False,
        conn: Optional[sqlite3.Connection] = None,
    ) -> Optional[Dict[str, Any]]:
        """Checks if a matching manual outreach event already exists to prevent duplicate submissions."""
        clean_email = recipient_email.strip().lower()
        clean_ext_ref = external_ref.strip() if external_ref and external_ref.strip() else None
        clean_draft_id = draft_id.strip() if draft_id and draft_id.strip() else None
        void_clause = "" if include_voided else " AND (is_voided IS NULL OR is_voided = 0)"

        def _query(active_conn: sqlite3.Connection) -> Optional[Dict[str, Any]]:
            if clean_ext_ref:
                row = active_conn.execute(
                    f"SELECT * FROM manual_outreach_log WHERE LOWER(recipient_email) = ? AND external_ref = ?{void_clause} LIMIT 1",
                    (clean_email, clean_ext_ref),
                ).fetchone()
                if row:
                    return dict(row)
            if clean_draft_id:
                row = active_conn.execute(
                    f"SELECT * FROM manual_outreach_log WHERE draft_id = ? AND LOWER(recipient_email) = ?{void_clause} LIMIT 1",
                    (clean_draft_id, clean_email),
                ).fetchone()
                if row:
                    return dict(row)
                row = active_conn.execute(
                    f"SELECT * FROM manual_outreach_log WHERE draft_id = ?{void_clause} LIMIT 1",
                    (clean_draft_id,),
                ).fetchone()
                if row:
                    return dict(row)
            return None

        if conn is not None:
            return _query(conn)
        with self._lock, self._get_connection() as own_conn:
            return _query(own_conn)

    def log_manual_outreach(
        self,
        candidate_id: str,
        recipient_email: str,
        subject: str,
        draft_id: Optional[str] = None,
        revision: Optional[int] = None,
        contact_id: Optional[str] = None,
        recipient_name: Optional[str] = None,
        channel: str = "email",
        logged_by: str = "local_operator",
        external_ref: Optional[str] = None,
        operator_notes: Optional[str] = None,
        confirmed_sent_externally: bool = True,
        conn: Optional[sqlite3.Connection] = None,
    ) -> Dict[str, Any]:
        """Record operator-confirmed manual external outbound communication atomically with duplicate & conflict detection."""
        import uuid

        valid_channels = {"email", "linkedin", "portal"}
        clean_channel = channel.strip().lower() if channel and channel.strip().lower() in valid_channels else "email"
        clean_email = recipient_email.strip().lower()
        clean_ext_ref = external_ref.strip() if external_ref and external_ref.strip() else None
        clean_draft_id = draft_id.strip() if draft_id and draft_id.strip() else None

        def _validate_match(existing_row: Dict[str, Any]) -> Dict[str, Any]:
            if existing_row.get("is_voided"):
                return {
                    "duplicate": False,
                    "conflict": True,
                    "conflict_reason": "voided_record",
                    "log_id": existing_row["log_id"],
                    "candidate_id": existing_row["candidate_id"],
                    "recipient_email": existing_row["recipient_email"],
                    "external_ref": existing_row.get("external_ref"),
                    "draft_id": existing_row.get("draft_id"),
                }
            row_email = (existing_row.get("recipient_email") or "").strip().lower()
            row_ext = (existing_row.get("external_ref") or "").strip() or None
            row_draft = (existing_row.get("draft_id") or "").strip() or None
            if (
                existing_row.get("candidate_id") != candidate_id
                or row_email != clean_email
                or (clean_draft_id and row_draft and row_draft != clean_draft_id)
                or (clean_ext_ref and row_ext and row_ext != clean_ext_ref)
            ):
                return {
                    "duplicate": False,
                    "conflict": True,
                    "conflict_reason": "identity_mismatch",
                    "log_id": existing_row["log_id"],
                    "candidate_id": existing_row["candidate_id"],
                    "recipient_email": existing_row["recipient_email"],
                    "external_ref": existing_row.get("external_ref"),
                    "draft_id": existing_row.get("draft_id"),
                }
            return self._format_manual_log_entry(existing_row, duplicate=True)

        with self._lock, self._immediate_transaction(conn) as tx_conn:
            if clean_ext_ref:
                ext_any = tx_conn.execute(
                    "SELECT * FROM manual_outreach_log WHERE external_ref = ? LIMIT 1",
                    (clean_ext_ref,),
                ).fetchone()
                if ext_any:
                    return _validate_match(dict(ext_any))

            existing = self.check_duplicate_manual_outreach(
                candidate_id=candidate_id,
                recipient_email=clean_email,
                draft_id=clean_draft_id,
                external_ref=clean_ext_ref,
                include_voided=True,
                conn=tx_conn,
            )
            if existing:
                return _validate_match(existing)

            log_id = f"log_{uuid.uuid4().hex[:16]}"
            now = datetime.now(timezone.utc).isoformat()
            try:
                tx_conn.execute(
                    """
                    INSERT INTO manual_outreach_log (
                        log_id, candidate_id, draft_id, revision, contact_id, recipient_email, recipient_name,
                        subject, channel, logged_by, external_ref, operator_notes, confirmed_sent_externally, logged_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        log_id, candidate_id, clean_draft_id, revision, contact_id, clean_email,
                        recipient_name, subject.strip(), clean_channel, logged_by,
                        clean_ext_ref, operator_notes, 1 if confirmed_sent_externally else 0, now,
                    ),
                )
            except sqlite3.IntegrityError:
                existing = self.check_duplicate_manual_outreach(
                    candidate_id=candidate_id,
                    recipient_email=clean_email,
                    draft_id=clean_draft_id,
                    external_ref=clean_ext_ref,
                    include_voided=True,
                    conn=tx_conn,
                )
                if existing:
                    return _validate_match(existing)
                raise

            return {
                "duplicate": False,
                "conflict": False,
                "log_id": log_id,
                "candidate_id": candidate_id,
                "draft_id": clean_draft_id,
                "revision": revision,
                "recipient_email": clean_email,
                "recipient_name": recipient_name,
                "subject": subject.strip(),
                "channel": clean_channel,
                "logged_by": logged_by,
                "external_ref": clean_ext_ref,
                "operator_notes": operator_notes,
                "confirmed_sent_externally": confirmed_sent_externally,
                "logged_at": now,
            }

    def list_manual_outreach_logs(self, candidate_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Retrieve logged manual outreach events."""
        with self._lock, self._get_connection() as conn:
            if candidate_id:
                cur = conn.execute(
                    "SELECT * FROM manual_outreach_log WHERE candidate_id = ? ORDER BY logged_at DESC LIMIT ?",
                    (candidate_id, limit),
                )
            else:
                cur = conn.execute(
                    "SELECT * FROM manual_outreach_log ORDER BY logged_at DESC LIMIT ?",
                    (limit,),
                )
            rows = cur.fetchall()
            return [dict(r) for r in rows]

    def log_operator_manual_sent(
        self,
        candidate_id: str,
        sender_account: str,
        recipient_email: str,
        sent_at: str,
        subject: Optional[str] = None,
        operator_notes: Optional[str] = None,
        recipient_name: Optional[str] = None,
        contact_id: Optional[str] = None,
        client_app: str = "thunderbird",
        idempotency_token: Optional[str] = None,
        logged_by: Optional[str] = None,
        conn: Optional[sqlite3.Connection] = None,
    ) -> Dict[str, Any]:
        """
        FLOW-02: Record an auditable operator-confirmed manual external email transmission
        sent via Thunderbird under BEGIN IMMEDIATE serialization without requiring a draft or SMTP configuration.
        """
        import uuid

        clean_sender = sender_account.strip().lower()
        clean_email = recipient_email.strip().lower()
        clean_subj = subject.strip() if subject and subject.strip() else f"Manual Outreach via {client_app}"
        clean_notes = operator_notes.strip() if operator_notes and operator_notes.strip() else None
        clean_token = idempotency_token.strip() if idempotency_token and idempotency_token.strip() else None

        def _validate_tb_match(row: sqlite3.Row) -> Dict[str, Any]:
            row_dict = dict(row)
            if row_dict.get("is_voided"):
                return {
                    "duplicate": False,
                    "conflict": True,
                    "conflict_reason": "voided_record",
                    "log_id": row_dict["log_id"],
                    "candidate_id": row_dict["candidate_id"],
                    "recipient_email": row_dict["recipient_email"],
                    "sender_account": row_dict.get("sender_account"),
                    "external_ref": row_dict.get("external_ref"),
                }
            row_email = (row_dict.get("recipient_email") or "").strip().lower()
            row_sender = (row_dict.get("sender_account") or "").strip().lower()
            row_ext = (row_dict.get("external_ref") or "").strip() or None
            if (
                row_dict.get("candidate_id") != candidate_id
                or row_email != clean_email
                or (row_sender and row_sender != clean_sender)
                or (
                    clean_token
                    and row_ext
                    and row_ext != clean_token
                    and not row_ext.startswith(f"{client_app}:")
                )
            ):
                return {
                    "duplicate": False,
                    "conflict": True,
                    "conflict_reason": "identity_mismatch",
                    "log_id": row_dict["log_id"],
                    "candidate_id": row_dict["candidate_id"],
                    "recipient_email": row_dict["recipient_email"],
                    "sender_account": row_dict.get("sender_account"),
                    "external_ref": row_dict.get("external_ref"),
                }
            return self._format_manual_log_entry(row_dict, duplicate=True)

        with self._lock, self._immediate_transaction(conn) as tx_conn:
            # 1. Explicit idempotency_token must match strictly on identity and never resurrect voided records
            if clean_token:
                tok_row = tx_conn.execute(
                    "SELECT * FROM manual_outreach_log WHERE external_ref = ? LIMIT 1",
                    (clean_token,),
                ).fetchone()
                if tok_row:
                    return _validate_tb_match(tok_row)

            # 2. Match active record by candidate, recipient, sender, sent_at (double-click / retry without token)
            existing = tx_conn.execute(
                """
                SELECT * FROM manual_outreach_log
                WHERE candidate_id = ? AND LOWER(recipient_email) = ? AND LOWER(sender_account) = ?
                  AND (is_voided IS NULL OR is_voided = 0)
                  AND sent_at = ?
                LIMIT 1
                """,
                (candidate_id, clean_email, clean_sender, sent_at),
            ).fetchone()
            if existing:
                return _validate_tb_match(existing)

            log_id = f"log_man_{uuid.uuid4().hex[:16]}"
            now = datetime.now(timezone.utc).isoformat()
            ext_ref = clean_token if clean_token else f"{client_app}:{clean_sender}:{clean_email}:{sent_at}"
            actor = logged_by.strip() if logged_by and logged_by.strip() else "local_operator"

            # Guard against synthetic ext_ref collision on an already-voided or mismatched row
            syn_row = tx_conn.execute(
                "SELECT * FROM manual_outreach_log WHERE LOWER(recipient_email) = ? AND external_ref = ? LIMIT 1",
                (clean_email, ext_ref),
            ).fetchone()
            if syn_row:
                if syn_row["is_voided"] and not clean_token:
                    # Distinct post-void transmission at identical timestamp: suffix with unique log_id
                    ext_ref = f"{ext_ref}:{log_id}"
                else:
                    return _validate_tb_match(syn_row)

            tx_conn.execute(
                """
                INSERT INTO manual_outreach_log (
                    log_id, candidate_id, draft_id, revision, contact_id, recipient_email, recipient_name,
                    subject, channel, logged_by, external_ref, operator_notes, confirmed_sent_externally,
                    logged_at, sender_account, sent_at, source, verification_status, client_app,
                    is_voided, imap_reconciliation_status
                ) VALUES (
                    ?, ?, NULL, NULL, ?, ?, ?,
                    ?, 'email', ?, ?, ?, 1,
                    ?, ?, ?, 'operator_manual_confirmation', 'manually_confirmed', ?,
                    0, 'pending_sync'
                )
                """,
                (
                    log_id, candidate_id, contact_id, clean_email, recipient_name,
                    clean_subj, actor, ext_ref, clean_notes,
                    now, clean_sender, sent_at, client_app,
                ),
            )
            return {
                "duplicate": False,
                "conflict": False,
                "log_id": log_id,
                "candidate_id": candidate_id,
                "recipient_email": clean_email,
                "sender_account": clean_sender,
                "sent_at": sent_at,
                "subject": clean_subj,
                "channel": "email",
                "logged_by": actor,
                "external_ref": ext_ref,
                "operator_notes": clean_notes,
                "confirmed_sent_externally": True,
                "logged_at": now,
                "source": "operator_manual_confirmation",
                "verification_status": "manually_confirmed",
                "client_app": client_app,
                "is_voided": 0,
            }

    def void_manual_outreach_log(
        self,
        log_id: str,
        void_reason: str,
        voided_by: str = "local_operator",
        conn: Optional[sqlite3.Connection] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        FLOW-02: Audited correction path for accidental manual confirmations.
        Marks the record as voided without deleting sent history.
        """
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._immediate_transaction(conn) as tx_conn:
            row = tx_conn.execute("SELECT * FROM manual_outreach_log WHERE log_id = ?", (log_id,)).fetchone()
            if not row:
                return None
            tx_conn.execute(
                """
                UPDATE manual_outreach_log
                SET is_voided = 1,
                    verification_status = 'voided',
                    voided_reason = ?,
                    voided_at = ?,
                    voided_by = ?
                WHERE log_id = ?
                """,
                (void_reason.strip(), now, voided_by, log_id),
            )
            updated = tx_conn.execute("SELECT * FROM manual_outreach_log WHERE log_id = ?", (log_id,)).fetchone()
            return dict(updated) if updated else None

    def get_manual_outreach_log(self, log_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._get_connection() as conn:
            row = conn.execute("SELECT * FROM manual_outreach_log WHERE log_id = ?", (log_id,)).fetchone()
            return dict(row) if row else None
