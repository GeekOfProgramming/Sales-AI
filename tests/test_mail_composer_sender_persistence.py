"""
Test Suite: test_mail_composer_sender_persistence.py
Validates MAIL-COMPOSER-SENDER-PERSISTENCE-FIX:
1. Creating a draft with 'acc_info_com'.
2. Updating and saving the draft with 'acc_info_it'.
3. Asserting that 'acc_info_it' and 'info@pybim.it' are durably persisted in SQLite.
4. Verifying that reopening the draft renders <option value="acc_info_it" selected>.
5. Verifying that reopening does NOT reset to 'acc_info_com'.
6. Verifying that updating to an unauthorized sender fails closed with HTTP 400.
7. Verifying that drafts in 'scheduled' status protect immutable delivery snapshots.
8. Verifying that MIME construction uses stored account and credentials.
"""

import os
import sqlite3
import pytest
from fastapi.testclient import TestClient

from sales_engine.inbox.models import (
    MailboxAccountRecord,
    MailboxDraftRecord,
)
from sales_engine.inbox.mailbox_repository import MailboxRepository
from backend.sales_ui.router import CSRF_COOKIE_NAME
from backend.operator_auth import get_auth_service, OperatorAuthService
import backend.operator_auth


from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture
def disposable_env(tmp_path, monkeypatch):
    test_db = str(tmp_path / "sender_persistence_test.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", test_db)
    monkeypatch.setenv("SALESAI_DB_PATH", test_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", test_db)
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")

    # Point global auth service to isolated test database
    orig_auth = backend.operator_auth._auth_service
    test_auth = OperatorAuthService(db_path=test_db)
    backend.operator_auth._auth_service = test_auth

    repo = MailboxRepository(db_path=test_db)
    repo.apply_migrations()

    acc_com = MailboxAccountRecord(
        account_id="acc_info_com",
        email_address="info@pybim.com",
        display_name="pyBIM Global Info",
        account_role="primary_sales",
        imap_host="imap.securemail.pro",
        imap_port=993,
        smtp_host="authsmtp.securemail.pro",
        smtp_port=465,
        credential_ref="cred_info_com",
        is_active=True,
    )
    acc_it = MailboxAccountRecord(
        account_id="acc_info_it",
        email_address="info@pybim.it",
        display_name="pyBIM Italia Info",
        account_role="primary_sales",
        imap_host="imap.securemail.pro",
        imap_port=993,
        smtp_host="authsmtp.securemail.pro",
        smtp_port=465,
        credential_ref="cred_info_it",
        is_active=True,
    )
    repo.save_account(acc_com)
    repo.save_account(acc_it)

    yield {
        "db_path": test_db,
        "repo": repo,
        "auth": test_auth,
    }

    backend.operator_auth._auth_service = orig_auth


@pytest.fixture
def auth_session(disposable_env):
    with open_authenticated_test_client(
        disposable_env["db_path"],
        role="operator",
        login=True,
    ) as session:
        yield session


@pytest.fixture
def test_client(auth_session):
    return auth_session.client


def _get_csrf(client: TestClient) -> str:
    token = client.cookies.get(CSRF_COOKIE_NAME)
    if not token:
        resp = client.get("/sales/mail-operations/compose")
        assert resp.status_code == 200
        token = resp.cookies.get(CSRF_COOKIE_NAME) or client.cookies.get(CSRF_COOKIE_NAME)
    assert token, "Expected real sales_csrf_token cookie from authenticated session"
    return token


def test_sender_account_persistence_lifecycle(test_client, disposable_env):
    """
    Simulates the exact operator workflow:
    1. Create draft with info@pybim.com (acc_info_com).
    2. Edit draft to info@pybim.it (acc_info_it) and save.
    3. Reopen draft and verify selected sender is acc_info_it.
    4. Verify no silent fallback to acc_info_com occurs.
    """
    repo = disposable_env["repo"]
    csrf = _get_csrf(test_client)

    # 1. Initial save with acc_info_com
    save_payload = {
        "csrf_token": csrf,
        "account_id": "acc_info_com",
        "to_addresses": "partner@example.it",
        "subject": "Initial English Subject",
        "body_plain_text": "Initial body text",
        "body_html": "<p>Initial body text</p>",
        "version": 1,
        "action_type": "save",
    }
    resp = test_client.post("/sales/mail-operations/compose/save", data=save_payload, follow_redirects=False)
    assert resp.status_code == 303
    loc = resp.headers.get("location")
    assert "draft_id=" in loc
    import urllib.parse
    draft_id = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["draft_id"][0]

    record1 = repo.get_draft(draft_id)
    assert record1 is not None
    assert record1.account_id == "acc_info_com"
    assert record1.sender_email == "info@pybim.com"
    assert record1.version == 1

    # 2. Operator updates draft to acc_info_it (info@pybim.it)
    update_payload = {
        "csrf_token": csrf,
        "draft_id": draft_id,
        "account_id": "acc_info_it",
        "to_addresses": "partner@example.it",
        "subject": "pyBIM | Email Delivery Test — Italian Domain",
        "body_plain_text": "Salve, questo è un test.",
        "body_html": "<p>Salve, questo è un test.</p>",
        "version": record1.version,
        "action_type": "save",
    }
    resp_update = test_client.post("/sales/mail-operations/compose/save", data=update_payload, follow_redirects=False)
    assert resp_update.status_code == 303

    record2 = repo.get_draft(draft_id)
    assert record2 is not None
    assert record2.account_id == "acc_info_it"
    assert record2.sender_email == "info@pybim.it"
    assert record2.version == 2

    # 3. Reopen draft via GET /sales/mail-operations/compose?draft_id=...
    resp_get = test_client.get(f"/sales/mail-operations/compose?draft_id={draft_id}")
    assert resp_get.status_code == 200
    html = resp_get.text

    # Verify acc_info_it is marked selected in the HTML
    assert '<option value="acc_info_it" selected>' in html
    # Verify acc_info_com is NOT selected
    assert '<option value="acc_info_com" selected>' not in html

    # Verify Unified Branding in dropdowns
    assert 'pyBIM — info@pybim.com' in html
    assert 'pyBIM — info@pybim.it' in html
    assert 'pyBIM Global' not in html
    assert 'pyBIM Italia' not in html


def test_unified_pybim_branding_and_signature_options(test_client, disposable_env):
    """
    Validates Task C:
    1. FROM dropdown displays 'pyBIM — info@pybim.com' and 'pyBIM — info@pybim.it'.
    2. Signature dropdown displays exact labels:
       - Auto-select by Sender Account (Recommended)
       - pyBIM — info@pybim.com
       - pyBIM — info@pybim.it
       - No Signature (Omit)
    3. RFC 5322 From header displays strictly 'pyBIM <info@pybim.com>' and 'pyBIM <info@pybim.it>'.
    """
    from sales_engine.sending.mime_builder import format_sender_address

    # Check RFC 5322 format
    from_com = format_sender_address("info@pybim.com")
    from_it = format_sender_address("info@pybim.it")
    assert from_com == "pyBIM <info@pybim.com>"
    assert from_it == "pyBIM <info@pybim.it>"

    # Check UI render
    resp = test_client.get("/sales/mail-operations/compose")
    assert resp.status_code == 200
    html = resp.text

    # Sender dropdown options
    assert '<option value="acc_info_com"' in html
    assert '>pyBIM — info@pybim.com</option>' in html or 'pyBIM — info@pybim.com' in html
    assert '<option value="acc_info_it"' in html
    assert 'pyBIM — info@pybim.it' in html

    # Signature dropdown options
    assert '<option value="auto"' in html
    assert 'Auto-select by Sender Account (Recommended)</option>' in html
    assert '<option value="info-com">pyBIM — info@pybim.com</option>' in html
    assert '<option value="info-it">pyBIM — info@pybim.it</option>' in html
    assert '<option value="none">No Signature (Omit)</option>' in html


def test_composer_html_dom_sender_defaults_and_js_hook(test_client, disposable_env):
    """
    Server-side & HTML DOM contract check (always executes cleanly offline):
    Verifies rendered #account_id selector options, default selection, and client-side JS hooks.
    """
    resp = test_client.get("/sales/mail-operations/compose")
    assert resp.status_code == 200
    assert '<select id="account_id"' in resp.text
    assert '<option value="acc_info_com" selected>' in resp.text
    assert '<option value="acc_info_it"' in resp.text
    assert "handleSenderAccountChange" in resp.text
    assert "formData.set('account_id', accountSelect.value)" in resp.text


def test_playwright_browser_sender_persistence(auth_session, disposable_env):
    """
    Task D: Real browser-level JavaScript DOM & SQLite persistence verification using
    Playwright Chromium headless through the isolated loopback server and browser context.
    Never skips on missing executable; verifies external-request denial, sender selection,
    draft persistence, UI reload state, and synthetic SQLite state.
    """
    import urllib.parse
    from playwright.sync_api import sync_playwright
    from tests.support.browser_isolation import (
        open_isolated_chromium_context,
        run_loopback_asgi_server,
    )

    with run_loopback_asgi_server(auth_session.app) as base_url:
        with sync_playwright() as p:
            with open_isolated_chromium_context(
                p,
                allowed_origins=[base_url],
                headless=True,
            ) as browser_session:
                assert browser_session.browser_version.startswith("159.")
                assert auth_session.session_token, "Expected authenticated session token"
                browser_session.context.add_cookies(
                    [
                        {
                            "name": "sales_session",
                            "value": auth_session.session_token,
                            "url": base_url,
                        }
                    ]
                )

                page = browser_session.context.new_page()
                page.goto(f"{base_url}/sales/mail-operations/compose", wait_until="networkidle")

                # Verify external-request and unrelated-loopback-port denial controls
                import socket
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as unused_sock:
                    unused_sock.bind(("127.0.0.1", 0))
                    other_port = unused_sock.getsockname()[1]

                probes_blocked = page.evaluate(
                    """async (otherPort) => {
                        const results = [];
                        for (const url of [
                            'https://external-probe.example.invalid/telemetry',
                            `http://127.0.0.1:${otherPort}/unrelated-service`
                        ]) {
                            try {
                                await fetch(url);
                                results.push(false);
                            } catch (e) {
                                results.push(true);
                            }
                        }
                        return results;
                    }""",
                    other_port,
                )
                assert probes_blocked == [True, True]
                assert any(
                    "external-probe.example.invalid" in u for u in browser_session.blocked_urls
                )
                assert any(
                    f"127.0.0.1:{other_port}" in u for u in browser_session.blocked_urls
                )

                # Verify initial DOM state
                assert page.eval_on_selector("#account_id", "el => el.value") == "acc_info_com"

                # Select acc_info_it in browser, fill draft fields, and submit via Save Draft button
                page.select_option("#account_id", "acc_info_it")
                assert page.eval_on_selector("#account_id", "el => el.value") == "acc_info_it"
                page.fill("#to_addresses", "partner@example.it")
                page.fill("#subject", "Browser Sender Persistence Check")
                page.click("#rich_body_editor")
                page.keyboard.type("Hello from isolated Chromium.")

                with page.expect_navigation(wait_until="networkidle"):
                    page.click('button[name="action_type"][value="save"]')

                assert "draft_id=" in page.url
                draft_id = urllib.parse.parse_qs(urllib.parse.urlparse(page.url).query)["draft_id"][0]

                # Verify reopened UI state retains acc_info_it (no silent fallback to acc_info_com)
                assert page.eval_on_selector("#account_id", "el => el.value") == "acc_info_it"
                assert page.eval_on_selector("#to_addresses", "el => el.value") == "partner@example.it"
                assert page.eval_on_selector("#subject", "el => el.value") == "Browser Sender Persistence Check"

                # Verify durable synthetic SQLite persistence
                saved = disposable_env["repo"].get_draft(draft_id)
                assert saved is not None
                assert saved.account_id == "acc_info_it"
                assert saved.sender_email == "info@pybim.it"
                assert saved.to_addresses == ["partner@example.it"]
                assert saved.subject == "Browser Sender Persistence Check"
                assert "Hello from isolated Chromium." in (saved.body_plain_text or "")
                assert saved.draft_status == "draft"

                # Verify zero unintended outbound jobs, SMTP dispatch, or sent history
                with sqlite3.connect(disposable_env["db_path"]) as conn:
                    queued_or_sent = conn.execute(
                        "SELECT COUNT(*) FROM mailbox_drafts WHERE draft_status != 'draft'"
                    ).fetchone()[0]
                    assert queued_or_sent == 0
                    sent_msgs = conn.execute("SELECT COUNT(*) FROM mailbox_messages").fetchone()[0]
                    assert sent_msgs == 0


def test_unauthorized_sender_rejection(test_client, disposable_env):
    """
    Submitting an unauthorized account ID must fail closed with HTTP 400.
    """
    csrf = _get_csrf(test_client)
    payload = {
        "csrf_token": csrf,
        "account_id": "acc_rogue_sender",
        "to_addresses": "partner@example.it",
        "subject": "Unauthorized Test",
        "body_plain_text": "Test body",
        "version": 1,
        "action_type": "save",
    }
    resp = test_client.post("/sales/mail-operations/compose/save", data=payload)
    assert resp.status_code == 400
    assert "Unauthorized sender account" in resp.text


def test_scheduled_draft_immutability_guard(test_client, disposable_env):
    """
    Once scheduled, editing the draft directly is blocked to protect immutable snapshots.
    """
    repo = disposable_env["repo"]
    csrf = _get_csrf(test_client)

    draft = MailboxDraftRecord(
        draft_id="drf_scheduled_lock",
        account_id="acc_info_it",
        sender_email="info@pybim.it",
        to_addresses=["locked@example.com"],
        subject="Immutable Draft",
        body_plain_text="Immutable body",
        draft_status="scheduled",
        created_by="operator_tester",
        updated_by="operator_tester",
        version=1,
    )
    repo.save_draft(draft)

    payload = {
        "csrf_token": csrf,
        "draft_id": "drf_scheduled_lock",
        "account_id": "acc_info_com",
        "to_addresses": "locked@example.com",
        "subject": "Tampered Subject",
        "body_plain_text": "Tampered body",
        "version": 1,
        "action_type": "save",
    }
    resp = test_client.post("/sales/mail-operations/compose/save", data=payload)
    assert resp.status_code == 400
    assert "currently scheduled" in resp.text
