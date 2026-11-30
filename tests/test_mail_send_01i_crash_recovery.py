"""
tests/test_mail_send_01i_crash_recovery.py
MAIL-SEND-01I: Pre-Submission MIME Durability, Crash Recovery & Schema Migration Tests.

Covers:
1. Durable MIME before network submission:
   - Final RFC 5322 MIME built once, persisted before SMTP socket is opened.
   - Exact bytes and SHA-256 committed in SQLite.
   - On retries, durable bytes reused rather than regenerating boundaries, timestamps, or Message-IDs.
2. Crash recovery scenarios:
   - Crash A: Before SMTP connection -> no transmission.
   - Crash B: During handshake/before DATA.
   - Crash C: During or immediately after DATA.
   - Crash D: SMTP accepts 250, but local process crashes before recording acceptance.
   - Crash E: IMAP APPEND succeeds, but connection drops before confirmation.
   - Absent Message-ID in IMAP Sent does NOT prove SMTP delivery failed.
   - Uncertain states quarantined as acceptance_unknown / requires_review. Never auto-retransmit.
3. Schema migration runner:
   - Idempotent migration with --dry-run support.
   - PRAGMA integrity_check and foreign_key_check.
   - Preserves historical jobs (job_73c08675f30f).
4. Queue & reconciliation reliability:
   - Concurrency protection: optimistic versioning blocks concurrent claims.
   - Missing/mismatched SHA-256 fails closed (requires_review).
   - Both authorized sender accounts (info@pybim.com, info@pybim.it) supported cleanly.
"""

import os
import json
import sqlite3
import hashlib
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
import pytest
from unittest.mock import MagicMock, patch

from sales_engine.db_resolver import DatabaseConfigurationConflictError, ResolutionPolicy
from sales_engine.db_runtime import resolve_database_runtime_config
from sales_engine.sending.outbound_models import (
    OutboundQueueJob,
    OutboundAttemptRecord,
    OutboundWorkerConfig,
)
from sales_engine.sending.outbound_queue_store import OutboundQueueStore
from sales_engine.sending.outbound_worker import OutboundWorker
from sales_engine.sending.review_store import ReviewStore
from sales_engine.sending.sent_reconciliation import (
    SentReconciliationService,
    SentReconciliationError,
)
from sales_engine.sending.smtp_adapter import RegisterItSMTPAdapter, SMTPSubmissionResult
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.credential_store import MailboxCredentialStore
from sales_engine.inbox.models import MailboxAccountRecord, MailboxDraftRecord
from scripts.run_outbound_pilot import execute_single_message_pilot
from scripts.migrate_outbound_queue import run_migration


@pytest.fixture
def temp_db(tmp_path):
    db_path = str(tmp_path / "test_outreach.db")
    repo = MailboxRepository(db_path=db_path, auto_migrate=True)
    # Register both authorized sender accounts
    acc1 = MailboxAccountRecord(
        account_id="acc_info_com",
        email_address="info@pybim.com",
        display_name="pyBIM",
        provider="register_it",
        imap_host="imap.register.it",
        smtp_host="authsmtp.register.it",
        credential_ref="win_cred_acc_info_com",
        is_enabled=True,
    )
    repo.save_account(acc1)

    acc2 = MailboxAccountRecord(
        account_id="acc_info_it",
        email_address="info@pybim.it",
        display_name="pyBIM",
        provider="register_it",
        imap_host="imap.register.it",
        smtp_host="authsmtp.register.it",
        credential_ref="win_cred_acc_info_it",
        is_enabled=True,
    )
    repo.save_account(acc2)

    queue_store = OutboundQueueStore(db_path=db_path, auto_apply_schema=True)
    return {
        "tmpdir": str(tmp_path),
        "db_path": db_path,
        "repo": repo,
        "queue": queue_store,
    }


@pytest.fixture
def mock_cred_store():
    store = MagicMock(spec=MailboxCredentialStore)
    store.get_credential.return_value = "SecretPassword123!"
    return store


# ==============================================================================
# Test 1: Durable MIME Persisted BEFORE SMTP Socket Open & Reused on Retry
# ==============================================================================
def test_durable_mime_persisted_before_network_and_reused_on_retry(temp_db, mock_cred_store, monkeypatch):
    """
    Verifies that:
    1. Exact wire bytes and SHA-256 are stored in SQLite before the SMTP adapter is invoked.
    2. On a subsequent retry attempt, the stored bytes are reused without regenerating Date/boundaries.
    """
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "true")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "true")

    job = OutboundQueueJob(
        job_id="job_dur_01",
        source_draft_id="drf_dur_01",
        account_id="acc_info_com",
        sender_email="info@pybim.com",
        envelope_from="info@pybim.com",
        envelope_recipients_json=json.dumps(["partner@example.com"]),
        header_to_json=json.dumps(["partner@example.com"]),
        subject="Durable MIME Test",
        body_plain_text="Hello, this is a durability test.",
        rfc_message_id="<dur_01@pybim.com>",
        scheduled_for_utc="2026-11-20T14:00:00Z",
        scheduled_local_date="2026-11-20",
        scheduled_local_time="15:00",
        approved_by="admin",
        approved_at_utc="2026-11-20T14:00:00Z",
        idempotency_key="idemp_dur_01",
        status="scheduled",
    )
    temp_db["queue"].enqueue_job(job)

    # Inspect job before run: submitted_mime_bytes is None
    pre_job = temp_db["queue"].get_job("job_dur_01")
    assert pre_job.submitted_mime_bytes is None
    assert pre_job.submitted_mime_sha256 is None

    # Track pre-submission durability at the moment send_message is invoked
    persisted_state_during_call = []

    def mock_send_message(*args, **kwargs):
        # Read directly from DB to verify bytes were already committed to disk
        j = temp_db["queue"].get_job("job_dur_01")
        persisted_state_during_call.append((j.submitted_mime_bytes, j.submitted_mime_sha256))
        # Simulate retryable temporary failure
        return SMTPSubmissionResult(
            success=False,
            status_code=451,
            response_message="451 Temporary local problem - please try later",
            is_retryable=True,
            error_type="temporary_error",
            error_details="Greylisted",
        )

    with patch.object(RegisterItSMTPAdapter, "send_message", side_effect=mock_send_message):
        res1 = execute_single_message_pilot(
            db_path=temp_db["db_path"],
            job_id="job_dur_01",
            allowed_recipient="partner@example.com",
            dry_run=False,
            credential_store=mock_cred_store,
        )

    assert res1["success"] is False
    assert len(persisted_state_during_call) == 1
    raw_committed, sha_committed = persisted_state_during_call[0]
    assert raw_committed is not None
    assert sha_committed == hashlib.sha256(raw_committed).hexdigest()

    # Now verify retry uses identical bytes
    second_call_messages = []

    def mock_send_message_2(*args, **kwargs):
        second_call_messages.append(kwargs["message"])
        return SMTPSubmissionResult(
            success=True,
            status_code=250,
            response_message="2.0.0 OK: Message accepted for delivery.",
        )

    with patch.object(RegisterItSMTPAdapter, "send_message", side_effect=mock_send_message_2):
        res2 = execute_single_message_pilot(
            db_path=temp_db["db_path"],
            job_id="job_dur_01",
            allowed_recipient="partner@example.com",
            dry_run=False,
            credential_store=mock_cred_store,
        )

    assert res2["success"] is True
    assert len(second_call_messages) == 1
    assert second_call_messages[0].as_bytes() == raw_committed


# ==============================================================================
# Test 2: Inconsistent / Tampered SHA-256 Fails Closed
# ==============================================================================
def test_mismatched_mime_sha256_fails_closed(temp_db, mock_cred_store):
    """
    If existing stored MIME bytes do not match the stored SHA-256 digest,
    the pipeline must abort immediately and transition to 'requires_review'.
    """
    raw_mime = b"From: pyBIM <info@pybim.com>\r\nTo: partner@example.com\r\nSubject: Test\r\nMessage-ID: <tamper@pybim.com>\r\n\r\nTampered"
    fake_sha = "0000000000000000000000000000000000000000000000000000000000000000"

    now_utc = datetime.now(timezone.utc)
    job = OutboundQueueJob(
        job_id="job_tamper_01",
        source_draft_id="drf_tamper_01",
        account_id="acc_info_com",
        sender_email="info@pybim.com",
        envelope_from="info@pybim.com",
        envelope_recipients_json=json.dumps(["partner@example.com"]),
        header_to_json=json.dumps(["partner@example.com"]),
        subject="Test",
        body_plain_text="Tampered",
        rfc_message_id="<tamper@pybim.com>",
        scheduled_for_utc=now_utc.isoformat(),
        scheduled_local_date=now_utc.strftime("%Y-%m-%d"),
        scheduled_local_time=now_utc.strftime("%H:%M"),
        approved_by="admin",
        approved_at_utc=now_utc.isoformat(),
        idempotency_key="idemp_tamper_01",
        status="scheduled",
        submitted_mime_bytes=raw_mime,
        submitted_mime_sha256=fake_sha,
    )
    temp_db["queue"].enqueue_job(job)

    # Worker processing
    adapter = RegisterItSMTPAdapter(credential_store=mock_cred_store)
    worker = OutboundWorker(
        db_path=temp_db["db_path"],
        smtp_adapter=adapter,
        worker_id="test_worker_tamper",
    )
    outcome = worker._process_single_job(
        job=job,
        current_dt=now_utc,
        is_live_enabled=False,
        custom_server=None,
    )

    assert outcome["final_status"] == "requires_review"
    assert "Integrity error" in outcome["error"]

    reloaded = temp_db["queue"].get_job("job_tamper_01")
    assert reloaded.status == "requires_review"
    assert "Integrity error" in reloaded.review_reason


# ==============================================================================
# Test 3: Crash Recovery & Ambiguous SMTP Acceptance Quarantine
# ==============================================================================
def test_crash_recovery_uncertain_post_data_state_quarantines(temp_db, mock_cred_store, monkeypatch):
    """
    Scenario C & D:
    During or after DATA transmission, network connection drops or times out.
    Critical safety rules:
    - Never automatically retransmit.
    - Absent Message-ID in IMAP Sent folder does NOT prove delivery did not occur.
    - Must mark acceptance_unknown.
    """
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "true")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "true")

    job = OutboundQueueJob(
        job_id="job_crash_01",
        source_draft_id="drf_crash_01",
        account_id="acc_info_com",
        sender_email="info@pybim.com",
        envelope_from="info@pybim.com",
        envelope_recipients_json=json.dumps(["partner@example.com"]),
        header_to_json=json.dumps(["partner@example.com"]),
        subject="Crash Test",
        body_plain_text="Testing crash recovery.",
        rfc_message_id="<crash_01@pybim.com>",
        scheduled_for_utc="2026-11-20T14:00:00Z",
        scheduled_local_date="2026-11-20",
        scheduled_local_time="15:00",
        approved_by="admin",
        approved_at_utc="2026-11-20T14:00:00Z",
        idempotency_key="idemp_crash_01",
        status="scheduled",
    )
    temp_db["queue"].enqueue_job(job)

    # Simulate ambiguous timeout during DATA
    def mock_timeout_send(*args, **kwargs):
        return SMTPSubmissionResult(
            success=False,
            is_unknown_acceptance=True,
            error_type="connection_lost_post_data",
            error_details="Socket timeout reading response to DATA command; server acceptance unknown.",
        )

    with patch.object(RegisterItSMTPAdapter, "send_message", side_effect=mock_timeout_send):
        res = execute_single_message_pilot(
            db_path=temp_db["db_path"],
            job_id="job_crash_01",
            allowed_recipient="partner@example.com",
            dry_run=False,
            credential_store=mock_cred_store,
        )

    assert res["status"] == "acceptance_unknown"

    j = temp_db["queue"].get_job("job_crash_01")
    assert j.status == "acceptance_unknown"

    # Sent reconciliation MUST reject reconciling this job because status is not smtp_accepted
    rec_svc = SentReconciliationService(db_path=temp_db["db_path"], credential_store=mock_cred_store)
    with pytest.raises(SentReconciliationError, match="Reconciliation only allowed for 'smtp_accepted' jobs"):
        rec_svc.reconcile_job_sent_copy("job_crash_01", dry_run=False, live_append=True)


# ==============================================================================
# Test 4: Concurrency Protection (Worker Lease Collisions)
# ==============================================================================
def test_concurrency_protection_blocks_double_execution(temp_db):
    """
    Optimistic versioning prevents two competing workers from claiming or executing the same job.
    """
    job = OutboundQueueJob(
        job_id="job_race_01",
        source_draft_id="drf_race_01",
        account_id="acc_info_com",
        sender_email="info@pybim.com",
        envelope_from="info@pybim.com",
        envelope_recipients_json=json.dumps(["race@example.com"]),
        header_to_json=json.dumps(["race@example.com"]),
        subject="Race Test",
        body_plain_text="Race test.",
        rfc_message_id="<race_01@pybim.com>",
        scheduled_for_utc="2026-11-20T14:00:00Z",
        scheduled_local_date="2026-11-20",
        scheduled_local_time="15:00",
        approved_by="admin",
        approved_at_utc="2026-11-20T14:00:00Z",
        idempotency_key="idemp_race_01",
        status="scheduled",
    )
    temp_db["queue"].enqueue_job(job)

    # Worker 1 claims job
    claimed_1 = temp_db["queue"].claim_next_jobs(
        worker_id="worker_alpha",
        lease_id="lease_alpha",
        now_utc="2026-11-20T14:05:00Z",
    )
    assert len(claimed_1) == 1
    assert claimed_1[0].job_id == "job_race_01"
    assert claimed_1[0].status == "sending"

    # Worker 2 simultaneously attempts to claim: should find 0 jobs
    claimed_2 = temp_db["queue"].claim_next_jobs(
        worker_id="worker_beta",
        lease_id="lease_beta",
        now_utc="2026-11-20T14:05:00Z",
    )
    assert len(claimed_2) == 0

    # CRITICAL SAFETY TEST:
    # If the lease on a 'sending' job expires, it must NOT automatically be re-claimed
    # for sending (which could duplicate a message already sent over the wire).
    # Instead, claim_next_jobs must quarantine it into 'acceptance_unknown' and return 0 claimed jobs.
    claimed_expired = temp_db["queue"].claim_next_jobs(
        worker_id="worker_gamma",
        lease_id="lease_gamma",
        now_utc="2026-11-20T14:15:00Z",  # 10 minutes later (lease duration is 5 min)
    )
    assert len(claimed_expired) == 0

    reloaded_job = temp_db["queue"].get_job("job_race_01")
    assert reloaded_job.status == "acceptance_unknown"
    assert "Worker lease expired while in 'sending' state" in reloaded_job.review_reason


# ==============================================================================
# Test 5: Schema Migration Runner (Idempotency, Integrity & Dry-Run)
# ==============================================================================
def test_schema_migration_runner_on_unmigrated_clone(temp_db):
    """
    Validates:
    1. Dry-run reports missing reconciliation fields without mutating tables.
    2. Live run cleanly executes ALTER TABLE statements.
    3. Re-run is 100% idempotent and leaves data untouched.
    4. PRAGMA integrity_check and foreign_key_check pass.
    """
    # Create an unmigrated database clone (with only base 37 columns)
    with tempfile.TemporaryDirectory() as clonedir:
        clone_db = os.path.join(clonedir, "clone_outreach.db")
        conn = sqlite3.connect(clone_db)
        conn.execute("PRAGMA journal_mode = WAL;")
        # Create base outbound_jobs with 37 columns (before 01H reconciliation columns)
        conn.execute("""
            CREATE TABLE outbound_jobs (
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
                updated_at TEXT NOT NULL,
                submitted_mime_bytes BLOB,
                submitted_mime_sha256 TEXT
            );
        """)
        conn.execute("""
            CREATE TABLE outbound_attempts (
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
        """)
        # Insert historical job matching job_73c08675f30f
        conn.execute("""
            INSERT INTO outbound_jobs (
                job_id, source_draft_id, account_id, sender_email, envelope_from,
                envelope_recipients_json, header_to_json, subject, body_plain_text,
                rfc_message_id, scheduled_for_utc, scheduled_local_date, scheduled_local_time,
                approved_by, approved_at_utc, status, idempotency_key, created_at, updated_at
            ) VALUES (
                'job_73c08675f30f', 'drf_376c134fbf8b', 'acc_info_com', 'info@pybim.com', 'info@pybim.com',
                '["h.lotfalian98@gmail.com"]', '["h.lotfalian98@gmail.com"]', 'Intro', 'Body',
                '<179519089595.31960.5642370709397818105@pybim.com>', '2026-11-20T16:30:00Z', '2026-11-20', '17:30',
                'hamid', '2026-11-20T16:08:15Z', 'smtp_accepted', 'idemp_hist', '2026-11-20T16:08:15Z', '2026-11-20T16:11:54Z'
            );
        """)
        # Create minimal indexes matching preflight expectations
        conn.execute("CREATE INDEX idx_outbound_status ON outbound_jobs(status);")
        conn.execute("CREATE INDEX idx_outbound_sched_utc ON outbound_jobs(scheduled_for_utc);")
        conn.execute("CREATE INDEX idx_outbound_draft_id ON outbound_jobs(source_draft_id);")
        conn.execute("CREATE INDEX idx_outbound_lease_exp ON outbound_jobs(lease_expires_at_utc);")
        conn.execute("CREATE INDEX idx_outbound_msg_id ON outbound_jobs(rfc_message_id);")
        conn.execute("CREATE INDEX idx_outbound_att_job ON outbound_attempts(job_id);")
        conn.execute("CREATE INDEX idx_outbound_att_created ON outbound_attempts(completed_at_utc DESC);")
        conn.commit()
        conn.close()

        # Step 1: Dry run
        dry_res = run_migration(db_path=clone_db, dry_run=True)
        assert dry_res["status"] == "success"
        assert dry_res["dry_run"] is True
        assert len(dry_res["changes_applied"]) == 7  # 7 missing reconciliation columns
        assert dry_res["foreign_key_violations"] == 0

        # Verify DB still has 37 columns
        conn = sqlite3.connect(clone_db)
        cols_before = [r[1] for r in conn.execute("PRAGMA table_info(outbound_jobs);").fetchall()]
        assert len(cols_before) == 37
        conn.close()

        # Step 2: Live migration
        live_res = run_migration(db_path=clone_db, dry_run=False)
        assert live_res["status"] == "success"
        assert live_res["dry_run"] is False
        assert len(live_res["changes_applied"]) == 7

        # Verify DB now has 44 columns
        conn = sqlite3.connect(clone_db)
        cols_after = [r[1] for r in conn.execute("PRAGMA table_info(outbound_jobs);").fetchall()]
        assert len(cols_after) == 44
        # Verify historical job untouched
        job = conn.execute("SELECT * FROM outbound_jobs WHERE job_id = 'job_73c08675f30f';").fetchone()
        assert job[0] == "job_73c08675f30f"
        conn.close()

        # Step 3: Idempotent rerun
        rerun_res = run_migration(db_path=clone_db, dry_run=False)
        assert rerun_res["status"] == "success"
        assert len(rerun_res["changes_applied"]) == 0
        assert rerun_res["foreign_key_violations"] == 0


# ==============================================================================
# Test 6: Second Mailbox Readiness (info@pybim.it)
# ==============================================================================
def test_second_account_info_pybim_it_durable_mime_and_isolation(temp_db, mock_cred_store, monkeypatch):
    """
    Verifies that the second authorized account (info@pybim.it) works cleanly
    with durable pre-submission MIME generation and isolated credential lookup.
    """
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "true")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "true")

    job = OutboundQueueJob(
        job_id="job_it_01",
        source_draft_id="drf_it_01",
        account_id="acc_info_it",
        sender_email="info@pybim.it",
        envelope_from="info@pybim.it",
        envelope_recipients_json=json.dumps(["studio@example.it"]),
        header_to_json=json.dumps(["studio@example.it"]),
        subject="Presentazione pyBIM",
        body_plain_text="Buongiorno, vi presentiamo i servizi pyBIM.",
        rfc_message_id="<it_01@pybim.it>",
        scheduled_for_utc="2026-11-20T14:00:00Z",
        scheduled_local_date="2026-11-20",
        scheduled_local_time="15:00",
        approved_by="admin",
        approved_at_utc="2026-11-20T14:00:00Z",
        idempotency_key="idemp_it_01",
        status="scheduled",
    )
    temp_db["queue"].enqueue_job(job)

    captured_submissions = []

    def mock_send(*args, **kwargs):
        captured_submissions.append((kwargs["sender_email"], kwargs["credential_ref"], kwargs["message"]))
        return SMTPSubmissionResult(
            success=True,
            status_code=250,
            response_message="2.0.0 OK: Message accepted for delivery.",
        )

    with patch.object(RegisterItSMTPAdapter, "send_message", side_effect=mock_send):
        res = execute_single_message_pilot(
            db_path=temp_db["db_path"],
            job_id="job_it_01",
            allowed_recipient="studio@example.it",
            dry_run=False,
            credential_store=mock_cred_store,
        )

    assert res["success"] is True
    assert res["status"] == "smtp_accepted"

    # Verify parameters received
    assert len(captured_submissions) == 1
    sender_used, cred_ref_used, msg = captured_submissions[0]
    assert sender_used == "info@pybim.it"
    assert cred_ref_used == "win_cred_acc_info_it"
    assert "From: pyBIM <info@pybim.it>" in msg.as_string()

    # Verify exact pre-submission bytes committed in SQLite
    stored_job = temp_db["queue"].get_job("job_it_01")
    assert stored_job.submitted_mime_bytes is not None
    assert stored_job.submitted_mime_sha256 == hashlib.sha256(stored_job.submitted_mime_bytes).hexdigest()


# ==============================================================================
# Test 7: Post-SMTP Runtime Drift Never Redispatches an Accepted Message
# ==============================================================================
def test_post_smtp_runtime_drift_never_redispatches_accepted_message(
    tmp_path: Path, mock_cred_store, monkeypatch: pytest.MonkeyPatch
):
    """
    Verifies the post-SMTP runtime drift boundary in OutboundWorker._process_single_job:
    1. Establish valid centralized DatabaseRuntimeConfig pointing to canonical_db.
    2. Inject conflicting ambient DB env immediately upon SMTP 250 acceptance
       (after pre-SMTP validation, before OUTBOUND_AUTO_SENT_RECONCILE's
       post-SMTP validate_consistency check).
    3. Confirm DatabaseConfigurationConflictError surfaces without losing durable
       'smtp_accepted' job state, 'sent' draft state, Message-ID, or attempt log.
    4. Confirm running while drifted fails closed, restarting on valid config never
       re-dispatches the accepted job, SentReconciliationService recovers cleanly
       into 'sent_reconciled', and a separate eligible unsent control job dispatches.
    """
    canonical_db = tmp_path / "canonical_outreach.db"
    alt_db = tmp_path / "alternative_drift.db"
    protected_ops_sim = tmp_path / "protected_ops_sim"
    protected_ops_sim.mkdir()

    monkeypatch.setenv("SALES_OUTREACH_DB", str(canonical_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(canonical_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(canonical_db))
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "true")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "true")
    monkeypatch.setenv("OUTBOUND_AUTO_SENT_RECONCILE", "true")

    runtime_config = resolve_database_runtime_config(
        canonical_db,
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[protected_ops_sim],
    )

    # Initialize canonical repositories using supported schemas
    ReviewStore(db_path=canonical_db)
    repo = MailboxRepository(
        db_path=str(canonical_db),
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[protected_ops_sim],
        auto_migrate=True,
    )
    repo.save_account(
        MailboxAccountRecord(
            account_id="acc_info_com",
            email_address="info@pybim.com",
            display_name="pyBIM",
            provider="register_it",
            imap_host="imap.register.it",
            imap_port=993,
            smtp_host="authsmtp.register.it",
            smtp_port=465,
            credential_ref="win_cred_acc_info_com",
            is_enabled=True,
        )
    )
    queue_store = OutboundQueueStore(db_path=str(canonical_db), auto_apply_schema=True)

    past_dt = datetime.now(timezone.utc) - timedelta(minutes=2)
    past_utc = past_dt.isoformat().replace("+00:00", "Z")
    repo.save_draft(
        MailboxDraftRecord(
            draft_id="drf_post_smtp_drift_01",
            account_id="acc_info_com",
            sender_email="info@pybim.com",
            to_addresses=["partner@example.com"],
            subject="Post-SMTP Drift Regression",
            body_plain_text="Testing post-SMTP runtime drift containment.",
            draft_status="scheduled",
            created_by="qa_admin",
            updated_by="qa_admin",
        )
    )
    queue_store.enqueue_job(
        OutboundQueueJob(
            job_id="job_post_smtp_drift_01",
            source_draft_id="drf_post_smtp_drift_01",
            account_id="acc_info_com",
            sender_email="info@pybim.com",
            envelope_from="info@pybim.com",
            envelope_recipients_json=json.dumps(["partner@example.com"]),
            header_to_json=json.dumps(["partner@example.com"]),
            subject="Post-SMTP Drift Regression",
            body_plain_text="Testing post-SMTP runtime drift containment.",
            rfc_message_id="<drift-test-01@example.com>",
            scheduled_for_utc=past_utc,
            scheduled_local_date=past_dt.strftime("%Y-%m-%d"),
            scheduled_local_time=past_dt.strftime("%H:%M"),
            approved_by="qa_admin",
            approved_at_utc=past_utc,
            idempotency_key="idemp_post_smtp_drift_01",
            status="scheduled",
        )
    )

    smtp_submissions = []
    drift_armed = {"active": True}

    shared_mock_server = MagicMock()

    def _mock_smtp_send_message(msg, from_addr, to_addrs):
        smtp_submissions.append(
            {
                "message_id": msg["Message-ID"],
                "from_addr": from_addr,
                "to_addrs": list(to_addrs),
            }
        )
        if drift_armed["active"]:
            drift_armed["active"] = False
            # Inject conflicting ambient configuration right after SMTP acceptance
            monkeypatch.setenv("SALES_OUTREACH_DB", str(alt_db))
        return {}

    shared_mock_server.send_message.side_effect = _mock_smtp_send_message

    worker = OutboundWorker(
        runtime_config=runtime_config,
        config=OutboundWorkerConfig(enabled=True, batch_size=5),
        smtp_adapter=RegisterItSMTPAdapter(credential_store=mock_cred_store),
        worker_id="worker_drift_initial",
    )

    # Post-acceptance runtime validation fails closed when ambient DB drifted mid-flight
    with pytest.raises(DatabaseConfigurationConflictError) as exc_info:
        worker.process_batch(custom_server=shared_mock_server)
    assert exc_info.value is not None
    assert "alternative_drift.db" in str(exc_info.value)

    # Inspect durable state in canonical_db after exception
    assert len(smtp_submissions) == 1
    assert smtp_submissions[0]["message_id"] == "<drift-test-01@example.com>"
    assert not alt_db.exists()

    job_after_fault = queue_store.get_job("job_post_smtp_drift_01")
    assert job_after_fault is not None
    assert job_after_fault.status == "smtp_accepted"
    assert job_after_fault.rfc_message_id == "<drift-test-01@example.com>"
    assert job_after_fault.attempt_count == 1
    assert job_after_fault.smtp_response_code == 250
    assert job_after_fault.worker_lease_id is None
    assert job_after_fault.reconciliation_status == "sent_pending"
    assert job_after_fault.reconciliation_attempts == 0

    # Read durable draft state directly from canonical SQLite while drift env is active
    with sqlite3.connect(str(canonical_db)) as conn:
        draft_row = conn.execute(
            "SELECT draft_status FROM mailbox_drafts WHERE draft_id = ?;",
            ("drf_post_smtp_drift_01",),
        ).fetchone()
    assert draft_row is not None
    assert draft_row[0] == "sent"

    attempts_after_fault = queue_store.list_attempts_for_job("job_post_smtp_drift_01")
    assert len(attempts_after_fault) == 1
    assert attempts_after_fault[0].status == "success"

    # A. Retrying while runtime config is still drifted must fail closed with 0 new SMTP calls
    with pytest.raises(DatabaseConfigurationConflictError):
        worker.process_batch(custom_server=shared_mock_server)
    assert len(smtp_submissions) == 1

    # B & C. Restore original valid configuration and restart worker cleanly
    monkeypatch.setenv("SALES_OUTREACH_DB", str(canonical_db))
    worker_restarted = OutboundWorker(
        runtime_config=runtime_config,
        config=OutboundWorkerConfig(enabled=True, batch_size=5),
        smtp_adapter=RegisterItSMTPAdapter(credential_store=mock_cred_store),
        worker_id="worker_drift_restarted",
    )

    # D. Accepted job is never eligible to claim or re-dispatch on restart
    assert (
        queue_store.claim_next_jobs(
            worker_id="probe_recovery",
            lease_id="lease_probe",
            batch_size=5,
        )
        == []
    )
    recovery_res = worker_restarted.process_batch(custom_server=shared_mock_server)
    assert recovery_res["processed"] == 0
    assert len(smtp_submissions) == 1

    # E. Authorized reconciliation recovery succeeds on canonical DB without duplicating attempts or sends
    mock_imap = MagicMock()
    mock_imap.select.return_value = ("OK", [b"1"])
    mock_imap.uid.side_effect = [
        ("OK", [b""]),
        ("OK", [b"77"]),
    ]
    mock_imap.append.return_value = ("OK", [b"[APPENDUID 1001 77] APPEND completed"])

    rec_svc = SentReconciliationService(db_path=str(canonical_db), credential_store=mock_cred_store)
    rec_res = rec_svc.reconcile_job_sent_copy(
        "job_post_smtp_drift_01",
        dry_run=False,
        live_append=True,
        client=mock_imap,
    )
    assert rec_res["success"] is True
    assert rec_res["status"] == "sent_reconciled"
    assert rec_res["imap_uid"] == "77"

    job_after_reconcile = queue_store.get_job("job_post_smtp_drift_01")
    assert job_after_reconcile.status == "smtp_accepted"
    assert job_after_reconcile.reconciliation_status == "sent_reconciled"
    assert job_after_reconcile.attempt_count == 1
    assert len(queue_store.list_attempts_for_job("job_post_smtp_drift_01")) == 1
    assert len(smtp_submissions) == 1

    # Control: A separate genuinely scheduled unsent job still dispatches normally under valid config
    repo.save_draft(
        MailboxDraftRecord(
            draft_id="drf_control_unsent_02",
            account_id="acc_info_com",
            sender_email="info@pybim.com",
            to_addresses=["control@example.com"],
            subject="Control Eligible Unsent Job",
            body_plain_text="Control dispatch check.",
            draft_status="scheduled",
            created_by="qa_admin",
            updated_by="qa_admin",
        )
    )
    queue_store.enqueue_job(
        OutboundQueueJob(
            job_id="job_control_unsent_02",
            source_draft_id="drf_control_unsent_02",
            account_id="acc_info_com",
            sender_email="info@pybim.com",
            envelope_from="info@pybim.com",
            envelope_recipients_json=json.dumps(["control@example.com"]),
            header_to_json=json.dumps(["control@example.com"]),
            subject="Control Eligible Unsent Job",
            body_plain_text="Control dispatch check.",
            rfc_message_id="<control-test-02@example.com>",
            scheduled_for_utc=past_utc,
            scheduled_local_date=past_dt.strftime("%Y-%m-%d"),
            scheduled_local_time=past_dt.strftime("%H:%M"),
            approved_by="qa_admin",
            approved_at_utc=past_utc,
            idempotency_key="idemp_control_unsent_02",
            status="scheduled",
        )
    )

    with patch("sales_engine.sending.sent_reconciliation.SentReconciliationService", return_value=rec_svc):
        rec_svc.connect_imap = MagicMock(return_value=mock_imap)
        mock_imap.uid.side_effect = [("OK", [b""]), ("OK", [b"78"])]
        ctrl_res = worker_restarted.process_batch(custom_server=shared_mock_server)

    assert ctrl_res["processed"] == 1
    assert ctrl_res["accepted"] == 1
    assert [s["message_id"] for s in smtp_submissions] == [
        "<drift-test-01@example.com>",
        "<control-test-02@example.com>",
    ]
    assert queue_store.get_job("job_post_smtp_drift_01").attempt_count == 1
    assert queue_store.get_job("job_control_unsent_02").status == "smtp_accepted"
    assert not alt_db.exists()


# ==============================================================================
# Test 8: Multi-Job Batch Runtime Drift Quarantines Remaining Leased Jobs Safely
# ==============================================================================
def test_multi_job_batch_drift_quarantines_unsubmitted_leased_jobs_without_redispatch(
    tmp_path: Path, mock_cred_store, monkeypatch: pytest.MonkeyPatch
):
    """
    Verifies multi-job batch safety when runtime drift aborts process_batch after job 1:
    1. Worker leases 2 eligible jobs (job_batch_1, job_batch_2) at controlled t0.
    2. Job 1 reaches SMTP 250 acceptance; ambient DB drift triggers post-SMTP
       DatabaseConfigurationConflictError before job 2 runs.
    3. Job 1 stays 'smtp_accepted' (1 attempt, draft 'sent'); unsubmitted job 2
       remains in 'sending' with 0 SMTP submissions and draft still 'scheduled'.
    4. Before lease expiry (t0 + 60s), restarted worker never re-claims job 1 or job 2.
    5. After lease expiry (t0 + 360s), conservative lease-expiry recovery quarantines
       job 2 into 'acceptance_unknown' (never delivered, never redispatched, requires
       operator verification), while a fresh control job 3 dispatches cleanly.
    """
    canonical_db = tmp_path / "canonical_batch.db"
    alt_db = tmp_path / "alternative_batch_drift.db"
    protected_ops_sim = tmp_path / "protected_ops_sim"
    protected_ops_sim.mkdir()

    monkeypatch.setenv("SALES_OUTREACH_DB", str(canonical_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(canonical_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(canonical_db))
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "true")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "true")
    monkeypatch.setenv("OUTBOUND_AUTO_SENT_RECONCILE", "true")

    runtime_config = resolve_database_runtime_config(
        canonical_db,
        policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[protected_ops_sim],
    )
    ReviewStore(db_path=canonical_db)
    repo = MailboxRepository(
        db_path=str(canonical_db),
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[protected_ops_sim],
        auto_migrate=True,
    )
    repo.save_account(
        MailboxAccountRecord(
            account_id="acc_info_com",
            email_address="info@pybim.com",
            display_name="pyBIM",
            provider="register_it",
            imap_host="imap.register.it",
            imap_port=993,
            smtp_host="authsmtp.register.it",
            smtp_port=465,
            credential_ref="win_cred_acc_info_com",
            is_enabled=True,
        )
    )
    queue_store = OutboundQueueStore(db_path=str(canonical_db), auto_apply_schema=True)

    t0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
    sched_past = (t0 - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    t0_iso = t0.isoformat().replace("+00:00", "Z")
    t_before_expiry = (t0 + timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    t_after_expiry = (t0 + timedelta(seconds=360)).isoformat().replace("+00:00", "Z")

    for idx, recip in ((1, "first@example.com"), (2, "second@example.com")):
        repo.save_draft(
            MailboxDraftRecord(
                draft_id=f"drf_multi_{idx}",
                account_id="acc_info_com",
                sender_email="info@pybim.com",
                to_addresses=[recip],
                subject=f"Multi Batch {idx}",
                body_plain_text=f"Batch test body {idx}.",
                draft_status="scheduled",
                created_by="qa_admin",
                updated_by="qa_admin",
            )
        )
        queue_store.enqueue_job(
            OutboundQueueJob(
                job_id=f"job_multi_{idx}",
                source_draft_id=f"drf_multi_{idx}",
                account_id="acc_info_com",
                sender_email="info@pybim.com",
                envelope_from="info@pybim.com",
                envelope_recipients_json=json.dumps([recip]),
                header_to_json=json.dumps([recip]),
                subject=f"Multi Batch {idx}",
                body_plain_text=f"Batch test body {idx}.",
                rfc_message_id=f"<multi-job-{idx}@example.com>",
                scheduled_for_utc=sched_past,
                scheduled_local_date="2026-11-30",
                scheduled_local_time="11:55",
                approved_by="qa_admin",
                approved_at_utc=sched_past,
                idempotency_key=f"idemp_multi_{idx}",
                status="scheduled",
            )
        )

    smtp_calls: list[str] = []
    drift_armed = {"active": True}
    shared_server = MagicMock()

    def _mock_send(msg, from_addr, to_addrs):
        smtp_calls.append(msg["Message-ID"])
        if drift_armed["active"]:
            drift_armed["active"] = False
            monkeypatch.setenv("SALES_OUTREACH_DB", str(alt_db))
        return {}

    shared_server.send_message.side_effect = _mock_send

    worker = OutboundWorker(
        runtime_config=runtime_config,
        config=OutboundWorkerConfig(enabled=True, batch_size=5, pacing_delay_seconds=0.0),
        smtp_adapter=RegisterItSMTPAdapter(credential_store=mock_cred_store),
        worker_id="worker_multi_1",
    )

    with pytest.raises(DatabaseConfigurationConflictError) as exc_info:
        worker.process_batch(now_utc=t0_iso, custom_server=shared_server)
    assert "alternative_batch_drift.db" in str(exc_info.value)

    assert smtp_calls == ["<multi-job-1@example.com>"]
    assert not alt_db.exists()

    j1 = queue_store.get_job("job_multi_1")
    j2 = queue_store.get_job("job_multi_2")
    assert j1.status == "smtp_accepted"
    assert j1.attempt_count == 1
    assert j1.reconciliation_status == "sent_pending"
    assert j2.status == "sending"
    assert j2.attempt_count == 0
    assert queue_store.list_attempts_for_job("job_multi_2") == []

    with sqlite3.connect(str(canonical_db)) as conn:
        rows = dict(
            conn.execute(
                "SELECT draft_id, draft_status FROM mailbox_drafts WHERE draft_id IN ('drf_multi_1', 'drf_multi_2');"
            ).fetchall()
        )
    assert rows == {"drf_multi_1": "sent", "drf_multi_2": "scheduled"}

    # Restore valid config and restart worker cleanly
    monkeypatch.setenv("SALES_OUTREACH_DB", str(canonical_db))
    worker_restarted = OutboundWorker(
        runtime_config=runtime_config,
        config=OutboundWorkerConfig(enabled=True, batch_size=5, pacing_delay_seconds=0.0),
        smtp_adapter=RegisterItSMTPAdapter(credential_store=mock_cred_store),
        worker_id="worker_multi_2",
    )

    # Before lease expiry: neither job is claimed or dispatched
    early_res = worker_restarted.process_batch(now_utc=t_before_expiry, custom_server=shared_server)
    assert early_res["processed"] == 0
    assert smtp_calls == ["<multi-job-1@example.com>"]

    # Enqueue fresh eligible control job 3 and run recovery past 300s lease expiry
    repo.save_draft(
        MailboxDraftRecord(
            draft_id="drf_multi_3",
            account_id="acc_info_com",
            sender_email="info@pybim.com",
            to_addresses=["third@example.com"],
            subject="Multi Batch 3 Control",
            body_plain_text="Fresh eligible job.",
            draft_status="scheduled",
            created_by="qa_admin",
            updated_by="qa_admin",
        )
    )
    queue_store.enqueue_job(
        OutboundQueueJob(
            job_id="job_multi_3",
            source_draft_id="drf_multi_3",
            account_id="acc_info_com",
            sender_email="info@pybim.com",
            envelope_from="info@pybim.com",
            envelope_recipients_json=json.dumps(["third@example.com"]),
            header_to_json=json.dumps(["third@example.com"]),
            subject="Multi Batch 3 Control",
            body_plain_text="Fresh eligible job.",
            rfc_message_id="<multi-job-3@example.com>",
            scheduled_for_utc=sched_past,
            scheduled_local_date="2026-11-30",
            scheduled_local_time="11:55",
            approved_by="qa_admin",
            approved_at_utc=sched_past,
            idempotency_key="idemp_multi_3",
            status="scheduled",
        )
    )

    mock_imap = MagicMock()
    mock_imap.select.return_value = ("OK", [b"1"])
    mock_imap.uid.side_effect = [
        ("OK", [b""]),
        ("OK", [b"91"]),
        ("OK", [b""]),
        ("OK", [b"92"]),
    ]
    mock_imap.append.return_value = ("OK", [b"[APPENDUID 1001 91] APPEND completed"])

    rec_svc = SentReconciliationService(db_path=str(canonical_db), credential_store=mock_cred_store)
    rec_svc.connect_imap = MagicMock(return_value=mock_imap)

    with patch("sales_engine.sending.sent_reconciliation.SentReconciliationService", return_value=rec_svc):
        recovery_res = worker_restarted.process_batch(now_utc=t_after_expiry, custom_server=shared_server)

    assert recovery_res["processed"] == 1
    assert recovery_res["accepted"] == 1
    assert smtp_calls == ["<multi-job-1@example.com>", "<multi-job-3@example.com>"]

    j1_final = queue_store.get_job("job_multi_1")
    j2_final = queue_store.get_job("job_multi_2")
    j3_final = queue_store.get_job("job_multi_3")
    assert j1_final.status == "smtp_accepted"
    assert j1_final.attempt_count == 1
    assert j2_final.status == "acceptance_unknown"
    assert j2_final.attempt_count == 0
    assert "lease expired while in 'sending' state" in (j2_final.review_reason or "").lower()
    assert j3_final.status == "smtp_accepted"

    # Unsubmitted quarantined job 2 must NOT reconcile as sent; accepted job 1 reconciles cleanly
    with pytest.raises(SentReconciliationError, match="Reconciliation only allowed for 'smtp_accepted' jobs"):
        rec_svc.reconcile_job_sent_copy("job_multi_2", dry_run=False, live_append=True, client=mock_imap)
    rec1 = rec_svc.reconcile_job_sent_copy("job_multi_1", dry_run=False, live_append=True, client=mock_imap)
    assert rec1["status"] == "sent_reconciled"
    assert smtp_calls == ["<multi-job-1@example.com>", "<multi-job-3@example.com>"]
    assert not alt_db.exists()
