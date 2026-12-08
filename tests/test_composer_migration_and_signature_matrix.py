import inspect
import sqlite3

import pytest

from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.models import MailboxAccountRecord, MailboxDraftRecord
from sales_engine.inbox.signatures import SIGNATURES_REGISTRY
from sales_engine.sending import outbound_worker
from sales_engine.sending.mime_builder import PYBIM_LOGO_CID, build_mime_message
from sales_engine.sending.outbound_models import OutboundQueueJob
from sales_engine.sending.outbound_queue_store import OutboundQueueStore
from sales_engine.sending.outbound_service import OutboundDispatchService

SIG_COM = SIGNATURES_REGISTRY["info@pybim.com"]
SIG_IT = SIGNATURES_REGISTRY["info@pybim.it"]
SIG_BY_MODE = {"info-com": SIG_COM, "info-it": SIG_IT}
ACCOUNT_EMAIL = {"acc_info_com": "info@pybim.com", "acc_info_it": "info@pybim.it"}
ACCOUNT_SIG = {"acc_info_com": SIG_COM, "acc_info_it": SIG_IT}
LOGO_PATTERNS = (
    "https://www.pybim.com/logo_white_transparent.png",
    "/static/brand/logo_white_transparent.png",
)


def _cid_html(sig_html: str) -> str:
    out = sig_html
    for pat in LOGO_PATTERNS:
        out = out.replace(pat, f"cid:{PYBIM_LOGO_CID}")
    return out


def _bodies(msg):
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    html_part = msg.get_body(preferencelist=("html",))
    html = html_part.get_content() if html_part is not None else ""
    return plain, html


def _assert_signature_content(msg, expected_sig, other_sig):
    plain, html = _bodies(msg)
    if expected_sig is None:
        assert SIG_COM["plain"] not in plain and SIG_IT["plain"] not in plain
        if SIG_COM["html"]:
            assert _cid_html(SIG_COM["html"]) not in html
        if SIG_IT["html"]:
            assert _cid_html(SIG_IT["html"]) not in html
        return
    assert plain.count(expected_sig["plain"]) == 1
    assert other_sig["plain"] not in plain
    if expected_sig["html"]:
        assert html.count(_cid_html(expected_sig["html"])) == 1
        assert _cid_html(other_sig["html"]) not in html


def _save_accounts(repo: MailboxRepository):
    for acc_id, em, disp in (
        ("acc_info_com", "info@pybim.com", "pyBIM Global"),
        ("acc_info_it", "info@pybim.it", "pyBIM Italia"),
    ):
        repo.save_account(
            MailboxAccountRecord(
                account_id=acc_id,
                email_address=em,
                display_name=disp,
                account_role="primary_sales",
                imap_host="imap.securemail.pro",
                imap_port=993,
                smtp_host="authsmtp.securemail.pro",
                smtp_port=465,
                credential_ref=f"cred_{acc_id}",
                is_active=True,
            )
        )


@pytest.fixture
def mail_env(tmp_path, monkeypatch):
    db_path = tmp_path / "sig_consistency.db"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_path))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_path))
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    repo = MailboxRepository(db_path=str(db_path))
    repo.apply_migrations()
    _save_accounts(repo)
    return {"db_path": str(db_path), "repo": repo}


def _make_ready_draft(repo, draft_id, account_id, signature_select):
    d = MailboxDraftRecord(
        draft_id=draft_id,
        account_id=account_id,
        sender_email=ACCOUNT_EMAIL[account_id],
        signature_select=signature_select,
        to_addresses=["client@example.com"],
        subject="Signature consistency",
        body_plain_text="Clean user body.",
        body_html_sanitized="<p>Clean user body.</p>",
        candidate_id=None,
        contact_id=None,
        draft_status="ready_to_schedule",
        created_by="admin",
        updated_by="admin",
        version=1,
    )
    repo.save_draft(d)
    return repo.get_draft(draft_id)


def _schedule(repo, draft_id):
    d = repo.get_draft(draft_id)
    return repo.schedule_draft(
        draft_id=draft_id,
        scheduled_for_utc="2026-12-20T10:00:00Z",
        scheduled_local_date="2026-12-20",
        scheduled_local_time="11:00",
        scheduled_timezone="Europe/Rome",
        operator_username="admin",
        expected_version=d.version,
    )


def _build_from_job(job):
    msg, _ = build_mime_message(
        sender_email=job.sender_email,
        to_addresses=["client@example.com"],
        subject=job.subject,
        body_plain_text=job.body_plain_text,
        body_html_sanitized=job.body_html_sanitized,
        rfc_message_id=job.rfc_message_id,
        account_id=job.account_id,
        signature_select=job.signature_select,
    )
    return msg


# ---------------------------------------------------------------------------
# 1. Additive, idempotent migrations with legacy schemas
# ---------------------------------------------------------------------------

def test_01_legacy_drafts_and_jobs_migrate_additively_and_idempotently(tmp_path):
    db_path = tmp_path / "legacy_mailbox.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("""
            CREATE TABLE mailbox_accounts (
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
        conn.execute("""
            INSERT INTO mailbox_accounts VALUES (
                'acc_info_it', 'info@pybim.it', 'pyBIM IT', 'register_it',
                'imap.securemail.pro', 993, 1, 'cred_it', 1, 10, 'configured',
                NULL, NULL, '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z'
            );
        """)
        conn.execute("""
            CREATE TABLE mailbox_drafts (
                draft_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                sender_email TEXT NOT NULL,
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
                created_by TEXT NOT NULL,
                updated_by TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)
        conn.execute("""
            INSERT INTO mailbox_drafts VALUES (
                'drf_legacy_sched', 'acc_info_it', 'info@pybim.it',
                '["client@example.it"]', '[]', '[]',
                'Legacy Subject', 'Legacy plain body', '<p>Legacy html body</p>',
                'cand:domain:example.it', 'contact:client@example.it',
                'scheduled', '2026-12-10T09:00:00Z', '2026-12-10', '10:00',
                'Europe/Rome', 'admin', '2026-12-01T10:00:00Z',
                'Legacy Subject', 'Legacy plain body', '<p>Legacy html body</p>',
                '["client@example.it"]',
                'admin', 'admin', 3, '2026-12-01T09:00:00Z', '2026-12-01T10:00:00Z'
            );
        """)

    repo = MailboxRepository(db_path=str(db_path))
    res1 = repo.apply_migrations()
    res2 = repo.apply_migrations()
    for res in (res1, res2):
        assert res["success"] is True and res["integrity"] == "ok" and res["fk_violations_count"] == 0

    d = repo.get_draft("drf_legacy_sched")
    assert d.signature_select == "auto"
    assert d.snapshot_signature_select is None  # legacy snapshot has no frozen selection
    assert (d.draft_id, d.account_id, d.sender_email) == ("drf_legacy_sched", "acc_info_it", "info@pybim.it")
    assert (d.subject, d.body_plain_text, d.body_html_sanitized) == ("Legacy Subject", "Legacy plain body", "<p>Legacy html body</p>")
    assert (d.candidate_id, d.contact_id, d.draft_status, d.version) == ("cand:domain:example.it", "contact:client@example.it", "scheduled", 3)
    assert d.snapshot_subject == "Legacy Subject" and d.snapshot_plain_text == "Legacy plain body"
    assert d.snapshot_html_sanitized == "<p>Legacy html body</p>"
    assert d.snapshot_to_addresses == ["client@example.it"]

    # Legacy outbound_jobs table (signature_select column dropped) migrates additively
    qstore = OutboundQueueStore(db_path=str(db_path))
    qstore.apply_schema()
    legacy_job = OutboundQueueJob(
        job_id="job_legacy_1",
        source_draft_id="drf_legacy_sched",
        account_id="acc_info_it",
        sender_email="info@pybim.it",
        envelope_from="info@pybim.it",
        envelope_recipients_json='["client@example.it"]',
        header_to_json='["client@example.it"]',
        subject="Legacy Subject",
        body_plain_text="Legacy plain body",
        body_html_sanitized="<p>Legacy html body</p>",
        rfc_message_id="<legacy@pybim.it>",
        scheduled_for_utc="2026-12-10T09:00:00Z",
        scheduled_local_date="2026-12-10",
        scheduled_local_time="10:00",
        approved_by="admin",
        approved_at_utc="2026-12-01T10:00:00Z",
        idempotency_key="idemp_legacy_1",
    )
    qstore.enqueue_job(legacy_job)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("ALTER TABLE outbound_jobs DROP COLUMN signature_select;")
    qstore.apply_schema()
    qstore.apply_schema()
    reloaded = qstore.get_job("job_legacy_1")
    assert reloaded.signature_select is None
    assert reloaded.idempotency_key == "idemp_legacy_1" and reloaded.rfc_message_id == "<legacy@pybim.it>"
    assert reloaded.body_plain_text == "Legacy plain body"

    # Legacy job keeps sender-matched signature behavior (IT account -> IT signature)
    msg = _build_from_job(reloaded)
    _assert_signature_content(msg, SIG_IT, SIG_COM)


# ---------------------------------------------------------------------------
# 2. Final signature behavior matrix: sender x mode, preview parity & MIME content
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("account_id", ["acc_info_com", "acc_info_it"])
@pytest.mark.parametrize("mode", ["auto", "info-com", "info-it", "none", None])
def test_02_mime_signature_matrix_all_modes_and_accounts(account_id, mode):
    sender = ACCOUNT_EMAIL[account_id]
    msg, _ = build_mime_message(
        sender_email=sender,
        to_addresses=["client@example.com"],
        subject="Matrix",
        body_plain_text="Clean user body.",
        body_html_sanitized="<p>Clean user body.</p>",
        account_id=account_id,
        signature_select=mode,
    )
    if mode == "none":
        expected, other = None, None
    elif mode in (None, "auto"):
        expected = ACCOUNT_SIG[account_id]
        other = SIG_IT if expected is SIG_COM else SIG_COM
    else:
        expected = SIG_BY_MODE[mode]
        other = SIG_IT if expected is SIG_COM else SIG_COM
    _assert_signature_content(msg, expected, other)
    # SMTP identity is always the account, never the signature choice
    assert sender in msg["From"]


def test_03_invalid_signature_mode_fails_closed_in_mime_builder():
    with pytest.raises(ValueError):
        build_mime_message(
            sender_email="info@pybim.com",
            to_addresses=["client@example.com"],
            subject="Bad",
            body_plain_text="Body",
            account_id="acc_info_com",
            signature_select="bogus",
        )


def test_04_body_already_containing_signature_is_not_duplicated():
    body_with_sig = "Clean user body.\n\n" + SIG_IT["plain"]
    html_with_sig = f"<p>Clean user body.</p><br><br>{SIG_COM['html']}"
    msg, _ = build_mime_message(
        sender_email="info@pybim.com",
        to_addresses=["client@example.com"],
        subject="Dup",
        body_plain_text=body_with_sig,
        body_html_sanitized=html_with_sig,
        account_id="acc_info_com",
        signature_select="info-it",
    )
    _assert_signature_content(msg, SIG_IT, SIG_COM)

    msg_none, _ = build_mime_message(
        sender_email="info@pybim.com",
        to_addresses=["client@example.com"],
        subject="StripToNone",
        body_plain_text=body_with_sig,
        body_html_sanitized=html_with_sig,
        account_id="acc_info_com",
        signature_select="none",
    )
    _assert_signature_content(msg_none, None, None)


# ---------------------------------------------------------------------------
# 3. Snapshot, job freezing, immutability, cancellation, duplicates
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("account_id,mode", [
    ("acc_info_com", "info-it"),   # cross-account explicit selection
    ("acc_info_it", "info-com"),   # cross-account explicit selection
    ("acc_info_it", "none"),
    ("acc_info_com", "auto"),
])
def test_05_schedule_snapshot_and_queued_job_freeze_signature(mail_env, account_id, mode):
    repo = mail_env["repo"]
    _make_ready_draft(repo, "drf_freeze", account_id, mode)
    sched = _schedule(repo, "drf_freeze")
    assert sched.draft_status == "scheduled"
    assert sched.snapshot_signature_select == mode

    svc = OutboundDispatchService(db_path=mail_env["db_path"])
    job = svc.queue_approved_draft("drf_freeze", operator_username="admin")
    assert job.signature_select == mode
    assert job.account_id == account_id and job.sender_email == ACCOUNT_EMAIL[account_id]

    # Mutable draft state changes AFTER freezing must not affect the queued job
    with sqlite3.connect(mail_env["db_path"]) as conn:
        conn.execute("UPDATE mailbox_drafts SET signature_select = ? WHERE draft_id = 'drf_freeze'",
                     ("info-com" if mode != "info-com" else "info-it",))
    stored = OutboundQueueStore(db_path=mail_env["db_path"]).get_job(job.job_id)
    assert stored.signature_select == mode
    reloaded_draft = repo.get_draft("drf_freeze")
    assert reloaded_draft.snapshot_signature_select == mode

    msg = _build_from_job(stored)
    if mode == "none":
        _assert_signature_content(msg, None, None)
    elif mode == "auto":
        exp = ACCOUNT_SIG[account_id]
        _assert_signature_content(msg, exp, SIG_IT if exp is SIG_COM else SIG_COM)
    else:
        exp = SIG_BY_MODE[mode]
        _assert_signature_content(msg, exp, SIG_IT if exp is SIG_COM else SIG_COM)


def test_06_cancel_schedule_clears_snapshot_and_reschedule_refreezes(mail_env):
    repo = mail_env["repo"]
    _make_ready_draft(repo, "drf_cancel", "acc_info_com", "info-it")
    sched = _schedule(repo, "drf_cancel")
    assert sched.snapshot_signature_select == "info-it"
    assert sched.snapshot_subject == "Signature consistency"

    cancelled = repo.cancel_schedule("drf_cancel", operator_username="admin", expected_version=sched.version)
    assert cancelled.draft_status == "ready_to_schedule"
    assert cancelled.snapshot_signature_select is None
    assert cancelled.snapshot_subject is None
    assert cancelled.signature_select == "info-it"  # mutable operator choice preserved

    # Operator edits the signature while unscheduled, then reschedules: new choice is frozen
    with sqlite3.connect(mail_env["db_path"]) as conn:
        conn.execute("UPDATE mailbox_drafts SET signature_select = 'none' WHERE draft_id = 'drf_cancel'")
    resched = _schedule(repo, "drf_cancel")
    assert resched.snapshot_signature_select == "none"


def test_07_duplicate_draft_copies_selection_but_not_snapshot(mail_env):
    repo = mail_env["repo"]
    _make_ready_draft(repo, "drf_src", "acc_info_it", "info-com")
    _schedule(repo, "drf_src")
    dup = repo.duplicate_draft("drf_src", operator_username="admin")
    assert dup.signature_select == "info-com"
    assert dup.snapshot_signature_select is None
    assert dup.draft_status == "draft"
    assert dup.account_id == "acc_info_it"


def test_08_legacy_scheduled_snapshot_without_selection_keeps_legacy_signature(mail_env):
    repo = mail_env["repo"]
    _make_ready_draft(repo, "drf_legacy_snap", "acc_info_it", "auto")
    _schedule(repo, "drf_legacy_snap")
    # Simulate pre-fix scheduled snapshot: no frozen selection recorded
    with sqlite3.connect(mail_env["db_path"]) as conn:
        conn.execute("UPDATE mailbox_drafts SET snapshot_signature_select = NULL WHERE draft_id = 'drf_legacy_snap'")
    svc = OutboundDispatchService(db_path=mail_env["db_path"])
    job = svc.queue_approved_draft("drf_legacy_snap", operator_username="admin")
    assert job.signature_select is None
    msg = _build_from_job(OutboundQueueStore(db_path=mail_env["db_path"]).get_job(job.job_id))
    _assert_signature_content(msg, SIG_IT, SIG_COM)


def test_09_worker_forwards_frozen_job_selection_to_mime_builder():
    src = inspect.getsource(outbound_worker)
    assert "signature_select=job.signature_select" in src
    assert "signature_select=draft" not in src  # worker must never read mutable draft state


class _FakeSMTPAdapter:
    host = "mock.smtp.local"
    port = 465

    def __init__(self):
        self.sent_messages = []

    def send_message(self, *, sender_email, credential_ref, envelope_recipients, message, live_send_enabled=False, custom_server=None):
        from sales_engine.sending.smtp_adapter import SMTPSubmissionResult

        assert live_send_enabled is False
        self.sent_messages.append((sender_email, message))
        return SMTPSubmissionResult(
            success=True,
            status_code=250,
            response_message="DRY RUN: simulated",
            is_simulated=True,
        )


@pytest.mark.parametrize("account_id,mode", [
    ("acc_info_com", "info-it"),
    ("acc_info_it", "info-com"),
    ("acc_info_it", "none"),
    ("acc_info_com", "auto"),
    ("acc_info_it", None),
])
def test_10_offline_worker_builds_and_hashes_frozen_signature_mime(mail_env, account_id, mode):
    import email as email_lib
    import hashlib
    from email.policy import default as default_policy
    from sales_engine.sending.outbound_models import OutboundWorkerConfig
    from sales_engine.sending.outbound_worker import OutboundWorker

    repo = mail_env["repo"]
    _make_ready_draft(repo, "drf_worker", account_id, mode or "auto")
    _schedule(repo, "drf_worker")
    if mode is None:
        with sqlite3.connect(mail_env["db_path"]) as conn:
            conn.execute("UPDATE mailbox_drafts SET snapshot_signature_select = NULL WHERE draft_id = 'drf_worker'")

    svc = OutboundDispatchService(db_path=mail_env["db_path"])
    job = svc.queue_approved_draft("drf_worker", operator_username="admin")

    # Mutate draft signature_select after queuing; worker must ignore mutable draft state
    with sqlite3.connect(mail_env["db_path"]) as conn:
        conn.execute(
            "UPDATE mailbox_drafts SET signature_select = ? WHERE draft_id = 'drf_worker'",
            ("info-com" if mode != "info-com" else "info-it",),
        )

    fake_smtp = _FakeSMTPAdapter()
    worker = OutboundWorker(
        db_path=mail_env["db_path"],
        config=OutboundWorkerConfig(enabled=False, batch_size=5),
        smtp_adapter=fake_smtp,
    )
    res = worker.process_batch(now_utc="2026-12-20T10:05:00Z", custom_server=object())
    assert res["processed"] == 1
    assert res["jobs"][0]["final_status"] == "dry_run_simulated"
    assert len(fake_smtp.sent_messages) == 1

    qstore = OutboundQueueStore(db_path=mail_env["db_path"])
    persisted = qstore.get_job(job.job_id)
    assert persisted.submitted_mime_bytes is not None
    assert persisted.submitted_mime_sha256 == hashlib.sha256(persisted.submitted_mime_bytes).hexdigest()

    built_msg = email_lib.message_from_bytes(persisted.submitted_mime_bytes, policy=default_policy)
    assert ACCOUNT_EMAIL[account_id] in built_msg["From"]
    if mode == "none":
        _assert_signature_content(built_msg, None, None)
    elif mode in ("auto", None):
        exp = ACCOUNT_SIG[account_id]
        _assert_signature_content(built_msg, exp, SIG_IT if exp is SIG_COM else SIG_COM)
    else:
        exp = SIG_BY_MODE[mode]
        _assert_signature_content(built_msg, exp, SIG_IT if exp is SIG_COM else SIG_COM)


def test_11_worker_detects_tampered_submitted_mime_bytes(mail_env):
    from sales_engine.sending.outbound_models import OutboundWorkerConfig
    from sales_engine.sending.outbound_worker import OutboundWorker

    repo = mail_env["repo"]
    _make_ready_draft(repo, "drf_tamper", "acc_info_com", "info-it")
    _schedule(repo, "drf_tamper")
    job = OutboundDispatchService(db_path=mail_env["db_path"]).queue_approved_draft(
        "drf_tamper", operator_username="admin"
    )

    fake_smtp = _FakeSMTPAdapter()
    worker = OutboundWorker(
        db_path=mail_env["db_path"],
        config=OutboundWorkerConfig(enabled=False, batch_size=5),
        smtp_adapter=fake_smtp,
    )
    first_res = worker.process_batch(now_utc="2026-12-20T10:05:00Z", custom_server=object())
    assert first_res["jobs"][0]["final_status"] == "dry_run_simulated"

    # Tamper with persisted MIME bytes without updating submitted_mime_sha256
    with sqlite3.connect(mail_env["db_path"]) as conn:
        conn.execute(
            "UPDATE outbound_jobs SET submitted_mime_bytes = ? WHERE job_id = ?",
            (b"Subject: Tampered\r\n\r\nFake", job.job_id),
        )

    second_res = worker.process_batch(now_utc="2026-12-20T10:06:00Z", custom_server=object())
    assert second_res["processed"] == 1
    assert second_res["jobs"][0]["final_status"] == "requires_review"
    assert "SHA-256 mismatch" in second_res["jobs"][0]["error"]
