import email
import sqlite3
import subprocess
import sys
from email.policy import default as default_policy

import pytest

from sales_engine.inbox.draft_export_service import (
    DraftExportError,
    DraftExportUncertainError,
    RegisterItDraftExportService,
)
from sales_engine.inbox.mailbox_repository import MailboxRepository
from sales_engine.inbox.models import MailboxAccountRecord, MailboxDraftRecord
from sales_engine.inbox.signatures import SIGNATURES_REGISTRY
from sales_engine.sending.outbound_service import OutboundDispatchService
from sales_engine.sending.outbound_queue_store import OutboundQueueStore


class _FakeIMAPClient:
    def __init__(
        self,
        *,
        list_lines=None,
        uidvalidity=987654,
        append_resp=b"[APPENDUID 987654 42] APPEND completed",
        append_exc=None,
        search_uids=None,
        search_exc=None,
    ):
        self.list_lines = list_lines if list_lines is not None else [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Drafts) "/" "Drafts"',
            b'(\\HasNoChildren \\Sent) "/" "Sent"',
        ]
        self.uidvalidity = uidvalidity
        self.append_resp = append_resp
        self.append_exc = append_exc
        self.search_uids = search_uids if search_uids is not None else []
        self.search_exc = search_exc
        self.appends = []
        self.logged_out = False

    def list(self):
        return "OK", self.list_lines

    def select(self, folder, readonly=False):
        return "OK", [b"1"]

    def status(self, folder, item):
        return "OK", [f'"{folder}" (UIDVALIDITY {self.uidvalidity})'.encode("ascii")]

    def uid(self, cmd, arg1, query):
        if self.search_exc is not None:
            raise self.search_exc
        joined = " ".join(self.search_uids).encode("ascii")
        return "OK", [joined]

    def append(self, folder, flags, date_time, message):
        self.appends.append(
            {
                "folder": folder,
                "flags": flags,
                "date_time": date_time,
                "message": message,
            }
        )
        if self.append_exc is not None:
            raise self.append_exc
        return "OK", [self.append_resp] if isinstance(self.append_resp, (bytes, str)) else self.append_resp

    def logout(self):
        self.logged_out = True
        return "BYE", [b"Logged out"]


class _FakeCredentialStore:
    def get_credential(self, ref):
        return f"secret_for_{ref}"


@pytest.fixture
def export_env(tmp_path):
    db_path = tmp_path / "draft_export_qa.db"
    repo = MailboxRepository(db_path=str(db_path))
    repo.apply_migrations()
    OutboundQueueStore(db_path=str(db_path)).apply_schema()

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
    return {"db_path": str(db_path), "repo": repo}


def _make_draft(
    repo: MailboxRepository,
    draft_id: str,
    *,
    account_id: str = "acc_info_it",
    signature_select: str = "info-com",
    to_addresses=None,
    cc_addresses=None,
    bcc_addresses=None,
    subject: str = "Proposta BIM — €15.000",
    body_plain: str = "Buongiorno, ecco il link: https://www.pybim.com/servizi",
    body_html: str = '<p>Buongiorno, ecco il <a href="https://www.pybim.com/servizi">link</a>.</p>',
    draft_status: str = "draft",
) -> MailboxDraftRecord:
    sender = "info@pybim.it" if account_id == "acc_info_it" else "info@pybim.com"
    d = MailboxDraftRecord(
        draft_id=draft_id,
        account_id=account_id,
        sender_email=sender,
        signature_select=signature_select,
        to_addresses=to_addresses if to_addresses is not None else ["cliente@example.it"],
        cc_addresses=cc_addresses or [],
        bcc_addresses=bcc_addresses or [],
        subject=subject,
        body_plain_text=body_plain,
        body_html_sanitized=body_html,
        draft_status=draft_status,
        created_by="admin",
        updated_by="admin",
        version=1,
    )
    return repo.save_draft(d)


@pytest.mark.parametrize("account_id,sig_mode,expected_sig_email", [
    ("acc_info_it", "info-com", "info@pybim.com"),
    ("acc_info_com", "info-it", "info@pybim.it"),
])
def test_01_export_both_accounts_preserves_mime_signature_and_uid(export_env, account_id, sig_mode, expected_sig_email):
    repo: MailboxRepository = export_env["repo"]
    _make_draft(
        repo,
        f"drf_{account_id}",
        account_id=account_id,
        signature_select=sig_mode,
        cc_addresses=["cc@example.it"],
        bcc_addresses=["bcc@example.it"],
    )
    fake_imap = _FakeIMAPClient(
        list_lines=[
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren) "/" "Bozze"',
        ],
        append_resp=b"[APPENDUID 445566 108] APPEND completed",
    )
    svc = RegisterItDraftExportService(
        db_path=export_env["db_path"],
        credential_store=_FakeCredentialStore(),
        imap_client_factory=lambda acc, pwd: fake_imap,
    )
    res = svc.export_draft_to_register_it(f"drf_{account_id}", operator_username="admin")
    assert res["success"] is True
    assert res["action"] == "EXPORTED"
    assert res["remote_folder"] == "Bozze"
    assert res["imap_uid"] == "108"
    assert res["imap_uidvalidity"] == 445566
    assert fake_imap.logged_out is True
    assert len(fake_imap.appends) == 1
    assert fake_imap.appends[0]["flags"] == r"(\Draft)"

    msg = email.message_from_bytes(fake_imap.appends[0]["message"], policy=default_policy)
    assert ("info@pybim.it" if account_id == "acc_info_it" else "info@pybim.com") in msg["From"]
    assert msg["Cc"] == "cc@example.it"
    assert msg["Bcc"] == "bcc@example.it"
    # Verify outbound SMTP build_mime_message still strips Bcc header
    from sales_engine.sending.mime_builder import build_mime_message
    smtp_msg, _ = build_mime_message(
        sender_email="info@pybim.it",
        to_addresses=["cliente@example.it"],
        subject="SMTP",
        body_plain_text="Body",
        bcc_addresses=["bcc@example.it"],
    )
    assert "bcc" not in {k.lower() for k in smtp_msg.keys()}
    assert "€15.000" in msg["Subject"]
    plain = msg.get_body(preferencelist=("plain",)).get_content()
    html = msg.get_body(preferencelist=("html",)).get_content()
    assert SIGNATURES_REGISTRY[expected_sig_email]["plain"] in plain
    assert 'href="https://www.pybim.com/servizi"' in html
    assert "cid:pybim-logo@pybim.com" in html

    saved = repo.get_draft(f"drf_{account_id}")
    assert saved.delivery_ownership == "REGISTER_IT_EXTERNAL"
    assert saved.export_status == "exported"
    assert saved.draft_status == "draft"
    assert saved.exported_remote_folder == "Bozze"
    assert saved.exported_imap_uid == "108"
    assert saved.exported_imap_uidvalidity == 445566
    assert saved.exported_rfc_message_id == msg["Message-ID"]
    assert OutboundQueueStore(db_path=export_env["db_path"]).get_job_by_draft_id(f"drf_{account_id}") is None


def test_02_ambiguous_or_missing_drafts_folder_fails_closed(export_env):
    repo: MailboxRepository = export_env["repo"]
    _make_draft(repo, "drf_ambig")
    ambig_imap = _FakeIMAPClient(
        list_lines=[
            b'(\\HasNoChildren) "/" "Drafts"',
            b'(\\HasNoChildren) "/" "Bozze"',
        ]
    )
    svc = RegisterItDraftExportService(
        db_path=export_env["db_path"],
        credential_store=_FakeCredentialStore(),
        imap_client_factory=lambda acc, pwd: ambig_imap,
    )
    with pytest.raises(DraftExportError, match="Ambiguous IMAP Drafts"):
        svc.export_draft_to_register_it("drf_ambig", operator_username="admin")
    assert len(ambig_imap.appends) == 0
    reloaded = repo.get_draft("drf_ambig")
    assert reloaded.export_status == "export_failed"
    assert reloaded.delivery_ownership == "SALESAI_INTERNAL"


def test_03_idempotent_repeat_and_concurrent_or_edited_blocks(export_env):
    repo: MailboxRepository = export_env["repo"]
    d = _make_draft(repo, "drf_idem")
    fake_imap = _FakeIMAPClient()
    svc = RegisterItDraftExportService(
        db_path=export_env["db_path"],
        credential_store=_FakeCredentialStore(),
        imap_client_factory=lambda acc, pwd: fake_imap,
    )
    first = svc.export_draft_to_register_it("drf_idem", operator_username="admin")
    assert first["action"] == "EXPORTED"

    # Identical repeat export must not call IMAP APPEND again
    second = svc.export_draft_to_register_it("drf_idem", operator_username="admin")
    assert second["action"] == "ALREADY_EXPORTED"
    assert len(fake_imap.appends) == 1

    # Editing after export increments version and blocks silent re-export
    d_after = repo.get_draft("drf_idem")
    d_after.subject = "Edited locally after export"
    repo.save_draft(d_after)
    with pytest.raises(DraftExportError, match="modified after export"):
        svc.export_draft_to_register_it("drf_idem", operator_username="admin")
    assert len(fake_imap.appends) == 1

    # Concurrent reservation lock rejects second concurrent export
    _make_draft(repo, "drf_lock")
    repo.reserve_draft_export("drf_lock", 1, "acc_info_it", "<lock@pybim.it>", "h", "op1")
    with pytest.raises(DraftExportError, match="already in progress"):
        svc.export_draft_to_register_it("drf_lock", operator_username="admin")


def test_04_uncertain_append_timeout_never_blindly_retries_and_recovers_if_present(export_env):
    repo: MailboxRepository = export_env["repo"]

    # Case A: APPEND times out, Message-ID search finds 0 -> EXPORT_UNCERTAIN, keeps REGISTER_IT_EXTERNAL
    _make_draft(repo, "drf_unc")
    timeout_imap = _FakeIMAPClient(append_exc=TimeoutError("IMAP socket timed out"), search_uids=[])
    svc_timeout = RegisterItDraftExportService(
        db_path=export_env["db_path"],
        credential_store=_FakeCredentialStore(),
        imap_client_factory=lambda acc, pwd: timeout_imap,
    )
    with pytest.raises(DraftExportUncertainError):
        svc_timeout.export_draft_to_register_it("drf_unc", operator_username="admin")
    assert len(timeout_imap.appends) == 1
    unc = repo.get_draft("drf_unc")
    assert unc.export_status == "export_uncertain"
    assert unc.delivery_ownership == "REGISTER_IT_EXTERNAL"
    with pytest.raises(DraftExportUncertainError):
        svc_timeout.export_draft_to_register_it("drf_unc", operator_username="admin")
    assert len(timeout_imap.appends) == 1  # No blind retry

    # Case B: APPEND raises, but Message-ID search finds exact 1 UID -> recovered cleanly
    _make_draft(repo, "drf_rec")
    calls = {"n": 0}

    class _RecoverIMAP(_FakeIMAPClient):
        def uid(self, cmd, arg1, query):
            calls["n"] += 1
            if calls["n"] == 1:
                return "OK", [b""]  # pre-APPEND check
            return "OK", [b"777"]  # post-APPEND recovery check

    rec_imap = _RecoverIMAP(append_exc=TimeoutError("Connection reset after APPEND"))
    svc_rec = RegisterItDraftExportService(
        db_path=export_env["db_path"],
        credential_store=_FakeCredentialStore(),
        imap_client_factory=lambda acc, pwd: rec_imap,
    )
    rec = svc_rec.export_draft_to_register_it("drf_rec", operator_username="admin")
    assert rec["action"] == "APPENDED_WITH_RECOVERY"
    assert rec["imap_uid"] == "777"
    assert repo.get_draft("drf_rec").export_status == "exported"


def test_05_delivery_ownership_and_safeguard_blocks(export_env):
    repo: MailboxRepository = export_env["repo"]
    _make_draft(repo, "drf_ext", draft_status="ready_to_schedule")
    svc = RegisterItDraftExportService(
        db_path=export_env["db_path"],
        credential_store=_FakeCredentialStore(),
        imap_client_factory=lambda acc, pwd: _FakeIMAPClient(),
    )
    svc.export_draft_to_register_it("drf_ext", operator_username="admin")

    # Internal scheduling and queueing must both be blocked for REGISTER_IT_EXTERNAL drafts
    with pytest.raises(ValueError, match="REGISTER_IT_EXTERNAL"):
        repo.schedule_draft(
            "drf_ext",
            scheduled_for_utc="2026-12-20T10:00:00Z",
            scheduled_local_date="2026-12-20",
            scheduled_local_time="11:00",
            scheduled_timezone="Europe/Rome",
            operator_username="admin",
        )

    with pytest.raises(ValueError, match="REGISTER_IT_EXTERNAL"):
        OutboundDispatchService(db_path=export_env["db_path"]).queue_approved_draft("drf_ext", "admin")

    # Internally scheduled draft cannot be exported
    _make_draft(repo, "drf_int", draft_status="ready_to_schedule")
    repo.schedule_draft(
        "drf_int",
        scheduled_for_utc="2026-12-20T10:00:00Z",
        scheduled_local_date="2026-12-20",
        scheduled_local_time="11:00",
        scheduled_timezone="Europe/Rome",
        operator_username="admin",
    )
    with pytest.raises(DraftExportError, match="Scheduled"):
        svc.export_draft_to_register_it("drf_int", operator_username="admin")

    # PEC recipient blocked
    _make_draft(repo, "drf_pec", to_addresses=["azienda@pec.it"])
    with pytest.raises(DraftExportError, match="pec_recipient_blocked"):
        svc.export_draft_to_register_it("drf_pec", operator_username="admin")


def test_06_legacy_migration_and_cli_script_parity(tmp_path):
    db_path = tmp_path / "legacy_export.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("""
            CREATE TABLE mailbox_accounts (
                account_id TEXT PRIMARY KEY,
                email_address TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT 'register_it',
                imap_host TEXT NOT NULL DEFAULT 'imap.securemail.pro',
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
                created_by TEXT NOT NULL,
                updated_by TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)
        conn.execute("""
            INSERT INTO mailbox_drafts (
                draft_id, account_id, sender_email, subject, body_plain_text,
                created_by, updated_by, version, created_at, updated_at
            ) VALUES (
                'drf_old', 'acc_info_com', 'info@pybim.com', 'Old', 'Body',
                'admin', 'admin', 2, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
            );
        """)

    subprocess.run(
        [sys.executable, "scripts/migrate_outbound_queue.py", "--db-path", str(db_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    repo = MailboxRepository(db_path=str(db_path))
    res = repo.apply_migrations()
    assert res["success"] and res["integrity"] == "ok" and res["fk_violations_count"] == 0
    old = repo.get_draft("drf_old")
    assert old.delivery_ownership == "SALESAI_INTERNAL"
    assert old.export_status == "not_exported"
    assert old.version == 2
